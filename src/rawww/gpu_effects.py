## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""GPU-проход плёночных эффектов пакетной ретуши на wgpu (WGSL).

Перенесены точные проходы Fotokor: префильтр по блоку исходника,
13-точечный downsample, каскадный tent-collapse свечения и ореола,
блики с уровнями апертуры и ghost/halo, тетраэдральная 3D-таблица LUT и
точное зерно Fotokor (`grain_hash`/`grain_layer`/`film_grain`). Кадр
обрабатывается как RGBA8 в storage-буферах; световые эффекты — в линейном
sRGB с точной кривой sRGB, зерно и LUT — в display-пространстве.

Модуль необязателен: если пакет `wgpu` не установлен, аппаратный адаптер
недоступен или шейдер упал, `try_finish` возвращает None, и вызывающая
сторона считает эффекты numpy-реализацией (`film_effects`). Отключить GPU
можно переменной окружения `RAWEWW_DISABLE_GPU_EFFECTS=1`.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import os
import struct
import sys
import threading
from typing import Any

import numpy as np

from .film_effects import (
    FLARE_GHOSTS,
    SURROUND_LEVEL,
    APERTURE_LEVELS,
    GLOW_WEIGHTS,
    GLARE_WEIGHTS,
    _aperture_kernel,
    _base_size,
    _halation_profile,
)

DISABLE_ENV = "RAWEWW_DISABLE_GPU_EFFECTS"
_MAX_GEOMETRIES = 4


def _wgpu():
    import wgpu  # noqa: PLC0415 — необязательная зависимость

    return wgpu


def _pack_vec4s(*values: float) -> bytes:
    data = [float(v) for v in values]
    while len(data) % 4:
        data.append(0.0)
    return struct.pack(f"<{len(data)}f", *data)


# --- WGSL ------------------------------------------------------------------

PRELUDE = """
fn smoothstepf(e0: f32, e1: f32, x: f32) -> f32 {
    let t = clamp((x - e0) / max(e1 - e0, 1e-6), 0.0, 1.0);
    return t * t * (3.0 - 2.0 * t);
}
fn luma3(c: vec3<f32>) -> f32 {
    return c.x * 0.2126 + c.y * 0.7152 + c.z * 0.0722;
}
fn srgb_to_linear3(c: vec3<f32>) -> vec3<f32> {
    let higher = pow((max(c, vec3<f32>(0.0)) + vec3<f32>(0.055)) / vec3<f32>(1.055), vec3<f32>(2.4));
    let lower = c / vec3<f32>(12.92);
    return select(higher, lower, c <= vec3<f32>(0.04045));
}
fn linear_to_srgb3(c: vec3<f32>) -> vec3<f32> {
    let safe = max(c, vec3<f32>(0.0));
    let higher = vec3<f32>(1.055) * pow(safe, vec3<f32>(1.0 / 2.4)) - vec3<f32>(0.055);
    let lower = safe * vec3<f32>(12.92);
    return select(higher, lower, safe <= vec3<f32>(0.0031308));
}
fn perceptual(l: f32) -> f32 {
    let safe = max(l, 0.0);
    if (safe <= 1.0) {
        return pow(safe, 1.0 / 2.2);
    }
    return 1.0 + pow(safe - 1.0, 1.0 / 2.2);
}
fn unpack_rgb(word: u32) -> vec3<f32> {
    return vec3<f32>(
        f32(word & 255u) / 255.0,
        f32((word >> 8u) & 255u) / 255.0,
        f32((word >> 16u) & 255u) / 255.0,
    );
}
fn pack_rgb(c: vec3<f32>) -> u32 {
    let v = vec3<u32>(round(clamp(c, vec3<f32>(0.0), vec3<f32>(1.0)) * 255.0));
    return v.r | (v.g << 8u) | (v.b << 16u) | (255u << 24u);
}
"""


def _struct(n_vec4: int) -> str:
    fields = ", ".join(f"v{i}: vec4<f32>" for i in range(n_vec4))
    return f"struct P {{ {fields} }};\n"


def _sample_fns(name: str, binding: str, *, light: bool = False) -> str:
    text = f"""
fn {name}(pos: vec2<f32>, size: vec2<f32>) -> vec4<f32> {{
    let c = clamp(pos, vec2<f32>(0.0), size - vec2<f32>(1.0));
    let p0 = vec2<i32>(floor(c));
    let p1 = min(p0 + vec2<i32>(1), vec2<i32>(size) - vec2<i32>(1));
    let f = c - vec2<f32>(p0);
    let w = i32(size.x);
    let a = {binding}[p0.y * w + p0.x];
    let b = {binding}[p0.y * w + p1.x];
    let c2 = {binding}[p1.y * w + p0.x];
    let d = {binding}[p1.y * w + p1.x];
    let top = a + (b - a) * f.x;
    let bot = c2 + (d - c2) * f.x;
    return top + (bot - top) * f.y;
}}
fn {name}_uv(uv: vec2<f32>, size: vec2<f32>) -> vec4<f32> {{
    return {name}(uv * size - vec2<f32>(0.5), size);
}}
"""
    if light:
        text += f"""
fn {name}_light(uv: vec2<f32>, size: vec2<f32>) -> vec4<f32> {{
    let p = uv * size - vec2<f32>(0.5);
    let i = floor(p);
    let f = p - i;
    let f2 = f * f;
    let f3 = f2 * f;
    let w0 = (vec2<f32>(1.0) - 3.0 * f + 3.0 * f2 - f3) / 6.0;
    let w1 = (vec2<f32>(4.0) - 6.0 * f2 + 3.0 * f3) / 6.0;
    let w2 = (vec2<f32>(1.0) + 3.0 * f + 3.0 * f2 - 3.0 * f3) / 6.0;
    let w3 = f3 / 6.0;
    let g0 = w0 + w1;
    let g1 = w2 + w3;
    let c0 = (i - vec2<f32>(0.5) + w1 / g0) / size;
    let c1 = (i + vec2<f32>(1.5) + w3 / g1) / size;
    let a = {name}(c0 * size - vec2<f32>(0.5), size);
    let b = {name}(vec2<f32>(c1.x, c0.y) * size - vec2<f32>(0.5), size);
    let c = {name}(vec2<f32>(c0.x, c1.y) * size - vec2<f32>(0.5), size);
    let d = {name}(c1 * size - vec2<f32>(0.5), size);
    return g0.y * (g0.x * a + g1.x * b) + g1.y * (g0.x * c + g1.x * d);
}}
"""
    return text


PREFILTER = (
    _struct(3)
    + """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read_write> bloom_out: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read_write> flare_out: array<vec4<f32>>;
@group(0) @binding(3) var<uniform> p: P;

@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let bw = u32(p.v0.x);
    let bh = u32(p.v0.y);
    if (id.x >= bw || id.y >= bh) { return; }
    let src_w = u32(p.v0.z);
    let src_h = u32(p.v0.w);
    let sy0 = id.y * src_h / bh;
    let sy1 = clamp((id.y + 1u) * src_h / bh, sy0 + 1u, src_h);
    let sx0 = id.x * src_w / bw;
    let sx1 = clamp((id.x + 1u) * src_w / bw, sx0 + 1u, src_w);
    let glow_cut = p.v2.x;
    let hal_cut = p.v2.y;
    let flare_cut = p.v2.z;
    let hal_range = p.v2.w;
    var bloom = vec4<f32>(0.0);
    var flare = vec3<f32>(0.0);
    for (var sy = sy0; sy < sy1; sy++) {
        for (var sx = sx0; sx < sx1; sx++) {
            let word = src[sy * src_w + sx];
            let raw = unpack_rgb(word);
            let clipped = smoothstepf(0.92, 1.0, max(raw.r, max(raw.g, raw.b)));
            let c = srgb_to_linear3(raw);
            let l = luma3(c);
            let grade = perceptual(l);
            let wg = smoothstepf(glow_cut, glow_cut + 0.3, grade);
            let wh = smoothstepf(hal_cut, hal_cut + hal_range, grade);
            let wf = smoothstepf(flare_cut, flare_cut + 0.1, grade);
            bloom += vec4<f32>(c * wg, l * wh);
            flare += c * (wf * (1.0 + 4.0 * clipped) * p.v1.w);
        }
    }
    let inv = 1.0 / f32((sy1 - sy0) * (sx1 - sx0));
    bloom_out[id.y * bw + id.x] = bloom * inv;
    flare_out[id.y * bw + id.x] = vec4<f32>(flare * inv, 1.0);
}
"""
)


def _down_wgsl() -> str:
    return (
        _struct(1)
        + """
@group(0) @binding(0) var<storage, read> src: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read_write> dst: array<vec4<f32>>;
@group(0) @binding(2) var<uniform> p: P;
"""
        + _sample_fns("sample_src", "src")
        + """
@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let dw = u32(p.v0.z);
    let dh = u32(p.v0.w);
    if (id.x >= dw || id.y >= dh) { return; }
    let size = vec2<f32>(p.v0.x, p.v0.y);
    let dst_size = vec2<f32>(p.v0.z, p.v0.w);
    let uv = (vec2<f32>(id.xy) + vec2<f32>(0.5)) / dst_size;
    let ts = vec2<f32>(1.0) / size;
    let a = sample_src_uv(uv + ts * vec2<f32>(-2.0, -2.0), size);
    let b = sample_src_uv(uv + ts * vec2<f32>(0.0, -2.0), size);
    let c = sample_src_uv(uv + ts * vec2<f32>(2.0, -2.0), size);
    let d = sample_src_uv(uv + ts * vec2<f32>(-1.0, -1.0), size);
    let e = sample_src_uv(uv + ts * vec2<f32>(1.0, -1.0), size);
    let f = sample_src_uv(uv + ts * vec2<f32>(-2.0, 0.0), size);
    let g = sample_src_uv(uv, size);
    let h = sample_src_uv(uv + ts * vec2<f32>(2.0, 0.0), size);
    let i = sample_src_uv(uv + ts * vec2<f32>(-1.0, 1.0), size);
    let j = sample_src_uv(uv + ts * vec2<f32>(1.0, 1.0), size);
    let k = sample_src_uv(uv + ts * vec2<f32>(-2.0, 2.0), size);
    let l = sample_src_uv(uv + ts * vec2<f32>(0.0, 2.0), size);
    let m = sample_src_uv(uv + ts * vec2<f32>(2.0, 2.0), size);
    let v = (d + e + i + j) * 0.125
        + (a + c + k + m) * 0.03125
        + (b + f + h + l) * 0.0625
        + g * 0.125;
    dst[id.y * dw + id.x] = v;
}
"""
    )


def _collapse_up_wgsl() -> str:
    return (
        _struct(2)
        + """
@group(0) @binding(0) var<storage, read> fine: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read> coarse: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read_write> dst: array<vec4<f32>>;
@group(0) @binding(3) var<uniform> p: P;
"""
        + _sample_fns("sample_fine", "fine")
        + _sample_fns("sample_coarse", "coarse")
        + """
@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let dw = u32(p.v0.x);
    let dh = u32(p.v0.y);
    if (id.x >= dw || id.y >= dh) { return; }
    let dst_size = vec2<f32>(p.v0.x, p.v0.y);
    let coarse_size = vec2<f32>(p.v0.z, p.v0.w);
    let uv = (vec2<f32>(id.xy) + vec2<f32>(0.5)) / dst_size;
    let tc = vec2<f32>(1.0) / coarse_size;
    let center = sample_coarse_uv(uv, coarse_size);
    let ax = sample_coarse_uv(uv + vec2<f32>(tc.x, 0.0), coarse_size)
        + sample_coarse_uv(uv - vec2<f32>(tc.x, 0.0), coarse_size);
    let ay = sample_coarse_uv(uv + vec2<f32>(0.0, tc.y), coarse_size)
        + sample_coarse_uv(uv - vec2<f32>(0.0, tc.y), coarse_size);
    let diag = sample_coarse_uv(uv + tc, coarse_size)
        + sample_coarse_uv(uv - tc, coarse_size)
        + sample_coarse_uv(uv + vec2<f32>(tc.x, -tc.y), coarse_size)
        + sample_coarse_uv(uv + vec2<f32>(-tc.x, tc.y), coarse_size);
    let tent = (center * 4.0 + (ax + ay) * 2.0 + diag) * (1.0 / 16.0);
    let f = fine[id.y * dw + id.x];
    let out_rgb = f.rgb * p.v1.x + tent.rgb * p.v1.z;
    let out_a = f.a * p.v1.y + tent.a * p.v1.w;
    dst[id.y * dw + id.x] = vec4<f32>(out_rgb, out_a);
}
"""
    )


def _aperture_wgsl() -> str:
    taps, total = _aperture_kernel()
    entries = ", ".join(f"vec3<f32>({x}.0, {y}.0, {w:.10f})" for x, y, w in taps)
    return (
        _struct(1)
        + """
@group(0) @binding(0) var<storage, read> src: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read_write> dst: array<vec4<f32>>;
@group(0) @binding(2) var<uniform> p: P;
const TAPS: array<vec3<f32>, """
        + str(len(taps))
        + "> = array<vec3<f32>, "
        + str(len(taps))
        + ">("
        + entries
        + f""");
@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
    let w = i32(p.v0.x);
    let h = i32(p.v0.y);
    if (i32(id.x) >= w || i32(id.y) >= h) {{ return; }}
    let pos = vec2<i32>(id.xy);
    var acc = vec3<f32>(0.0);
    for (var k = 0u; k < {len(taps)}u; k++) {{
        let tap = TAPS[k];
        let q = pos + vec2<i32>(tap.xy);
        if (q.x >= 0 && q.y >= 0 && q.x < w && q.y < h) {{
            acc += src[q.y * w + q.x].rgb * tap.z;
        }}
    }}
    dst[id.y * u32(w) + id.x] = vec4<f32>(acc / {total:.10f}, 1.0);
}}
"""
    )


def _flare_source_wgsl() -> str:
    return (
        _struct(2)
        + """
@group(0) @binding(0) var<storage, read> l0: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read> surround: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read_write> dst: array<vec4<f32>>;
@group(0) @binding(3) var<uniform> p: P;
"""
        + _sample_fns("sample_l0", "l0")
        + _sample_fns("sample_surround", "surround")
        + """
@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let dw = u32(p.v1.x);
    let dh = u32(p.v1.y);
    if (id.x >= dw || id.y >= dh) { return; }
    let dst_size = vec2<f32>(p.v1.x, p.v1.y);
    let uv = (vec2<f32>(id.xy) + vec2<f32>(0.5)) / dst_size;
    let f = sample_l0_uv(uv, vec2<f32>(p.v0.x, p.v0.y)).rgb;
    let s = sample_surround_uv(uv, vec2<f32>(p.v0.z, p.v0.w)).rgb;
    let l = luma3(f);
    let sl = luma3(s);
    let compact = smoothstepf(1.2, 4.0, l / max(sl, 1e-6));
    let compressed = f / (1.0 + l * 0.05);
    let weight = 0.05 + 0.95 * compact * compact;
    dst[id.y * dw + id.x] = vec4<f32>(compressed * weight, 1.0);
}
"""
    )


FLARE_GHOST_ENTRIES = ", ".join(
    f"vec4<f32>({m}, {size}, {coef}, 0.0)" for m, size, _tint, coef in FLARE_GHOSTS
)
FLARE_TINT_ENTRIES = ", ".join(
    f"vec3<f32>({t[0]}, {t[1]}, {t[2]})" for _m, _s, t, _c in FLARE_GHOSTS
)


def _flare_compose_wgsl() -> str:
    samples = "\n".join(
        _sample_fns(f"sample_{name}", name) for name in ("glare", "ap1", "ap2", "ap3", "ap4")
    )
    return (
        _struct(3)
        + """
@group(0) @binding(0) var<storage, read> glare: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read> ap1: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read> ap2: array<vec4<f32>>;
@group(0) @binding(3) var<storage, read> ap3: array<vec4<f32>>;
@group(0) @binding(4) var<storage, read> ap4: array<vec4<f32>>;
@group(0) @binding(5) var<storage, read_write> dst: array<vec4<f32>>;
@group(0) @binding(6) var<uniform> p: P;
"""
        + samples
        + f"""
const GHOSTS: array<vec4<f32>, 8> = array<vec4<f32>, 8>({FLARE_GHOST_ENTRIES});
const GHOST_TINTS: array<vec3<f32>, 8> = array<vec3<f32>, 8>({FLARE_TINT_ENTRIES});

fn frame_fade(uv: vec2<f32>) -> f32 {{
    let edge = min(uv, vec2<f32>(1.0) - uv);
    let fade = smoothstep(vec2<f32>(-0.02), vec2<f32>(0.04), edge);
    return fade.x * fade.y;
}}

fn aperture_level(level: i32, uv: vec2<f32>) -> vec3<f32> {{
    switch (level) {{
        case 1: {{ return sample_ap1_uv(uv, vec2<f32>(p.v1.x, p.v1.y)).rgb; }}
        case 2: {{ return sample_ap2_uv(uv, vec2<f32>(p.v1.z, p.v1.w)).rgb; }}
        case 3: {{ return sample_ap3_uv(uv, vec2<f32>(p.v2.x, p.v2.y)).rgb; }}
        default: {{ return sample_ap4_uv(uv, vec2<f32>(p.v2.z, p.v2.w)).rgb; }}
    }}
}}

fn aperture(lod: f32, uv: vec2<f32>) -> vec3<f32> {{
    let l = clamp(lod, 1.0, 4.0);
    let i = i32(floor(l));
    let lo = aperture_level(i, uv);
    let hi = aperture_level(min(i + 1, 4), uv);
    return mix(lo, hi, l - f32(i));
}}

@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
    let dw = u32(p.v0.x);
    let dh = u32(p.v0.y);
    if (id.x >= dw || id.y >= dh) {{ return; }}
    let aspect = p.v0.z;
    let dst_size = vec2<f32>(p.v0.x, p.v0.y);
    let uv0 = (vec2<f32>(id.xy) + vec2<f32>(0.5)) / dst_size;
    let r = uv0 - vec2<f32>(0.5);
    let glare_v = sample_glare_uv(uv0, dst_size).rgb;

    var ghosts = vec3<f32>(0.0);
    for (var gi = 0u; gi < 8u; gi++) {{
        let g = GHOSTS[gi];
        let t = GHOST_TINTS[gi];
        let lod = log2(max(g.y / (abs(g.x) * 5.0), 1.0));
        var c = vec3<f32>(0.0);
        for (var ch = 0; ch < 3; ch++) {{
            let scale = g.x * (1.0 + 0.03 * f32(ch - 1));
            let uv2 = vec2<f32>(0.5) + r / scale;
            let off = length((uv2 - vec2<f32>(0.5)) * vec2<f32>(aspect, 1.0));
            let w = frame_fade(uv2) * (1.0 - smoothstepf(0.2, 0.75, off));
            c[ch] = aperture(lod, uv2)[ch] * w;
        }}
        ghosts += (c * t) * g.z;
    }}

    let aspect_v = vec2<f32>(aspect, 1.0);
    let ra = r * aspect_v;
    let d = length(ra);
    let toward = ra / max(d, 1e-5);
    var halo = vec3<f32>(0.0);
    for (var ch = 0; ch < 3; ch++) {{
        let radius = 0.4 * (1.0 + 0.025 * f32(ch - 1));
        let s = -toward * (d - radius);
        let suv = vec2<f32>(0.5) + s / aspect_v;
        let w = pow(max(1.0 - length(s) / 0.6, 0.0), 4.0) * frame_fade(suv);
        halo[ch] = aperture(3.2, suv)[ch] * w;
    }}
    halo *= vec3<f32>(0.85, 0.92, 1.0);
    let out_rgb = glare_v * 0.4 + ghosts * 0.35 + halo * 0.22;
    dst[id.y * dw + id.x] = vec4<f32>(out_rgb, 1.0);
}}
"""
    )


def _compose_wgsl() -> str:
    return (
        _struct(4)
        + """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> bloom: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read> flare: array<vec4<f32>>;
@group(0) @binding(3) var<storage, read_write> dst: array<u32>;
@group(0) @binding(4) var<uniform> p: P;
"""
        + _sample_fns("sample_bloom", "bloom", light=True)
        + _sample_fns("sample_flare", "flare", light=True)
        + """
@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let w = u32(p.v0.x);
    let h = u32(p.v0.y);
    if (id.x >= w || id.y >= h) { return; }
    let word = src[id.y * w + id.x];
    var lin = srgb_to_linear3(unpack_rgb(word));
    let full = vec2<f32>(p.v2.w, p.v3.x);
    let uv = (vec2<f32>(p.v2.y, p.v2.z) + vec2<f32>(id.xy) + vec2<f32>(0.5)) / full;
    let glow = p.v1.z;
    let halation = p.v1.w;
    let flares = p.v2.x;
    if (glow > 0.0 || halation > 0.0) {
        let b = sample_bloom_light(uv, vec2<f32>(p.v0.z, p.v0.w));
        if (glow > 0.0) {
            let luma = luma3(max(lin, vec3<f32>(0.0)));
            let depth = 0.5 + 0.5 * smoothstepf(0.0, 0.2, luma);
            let strength = glow * (0.35 + 0.85 * glow) * depth;
            let protection = 1.0 - smoothstepf(1.0, 2.2, luma);
            let tinted = b.rgb * vec3<f32>(1.03, 1.0, 0.97);
            lin += tinted * (strength * protection);
        }
        if (halation > 0.0) {
            let amount = halation;
            let e = max(b.a, 0.0);
            let luma = luma3(max(lin, vec3<f32>(0.0)));
            let pp = clamp(pow(max(luma, 0.0), 1.0 / 2.2), 0.0, 1.5);
            let cut = 0.45 + 0.43 * (1.0 - amount);
            let mask = smoothstepf(cut, cut + 0.12, pp);
            let gate = 1.0 - smoothstepf(0.75, 1.0, pp);
            let st = amount * (0.8 + 1.2 * amount) * 2.6 * e * (1.0 - 0.7 * mask) * gate;
            let blend = smoothstepf(0.0, 0.6, clamp(e, 0.0, 1.0));
            let tint = mix(vec3<f32>(1.0, 0.12, 0.02), vec3<f32>(1.0, 0.34, 0.10), blend);
            let affected = lin + (vec3<f32>(luma) - lin) * (mask * 0.10);
            lin = affected + tint * st;
        }
    }
    if (flares > 0.0) {
        let f = sample_flare_light(uv, vec2<f32>(p.v1.x, p.v1.y)).rgb;
        let protection = 1.0 - smoothstepf(1.0, 2.2, luma3(max(lin, vec3<f32>(0.0))));
        lin += f * (flares * protection);
    }
    dst[id.y * w + id.x] = pack_rgb(linear_to_srgb3(lin));
}
"""
    )


def _lut_wgsl() -> str:
    return (
        _struct(3)
        + """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> table: array<f32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;
@group(0) @binding(3) var<uniform> p: P;

fn lut_fetch(r: i32, g: i32, b: i32, size: i32) -> vec3<f32> {
    let idx = (r + g * size + b * size * size) * 3;
    return vec3<f32>(table[idx], table[idx + 1], table[idx + 2]);
}

@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let w = u32(p.v0.x);
    let h = u32(p.v0.y);
    if (id.x >= w || id.y >= h) { return; }
    let c = unpack_rgb(src[id.y * w + id.x]);
    let domain_min = vec3<f32>(p.v1.x, p.v1.y, p.v1.z);
    let inv_span = vec3<f32>(p.v2.x, p.v2.y, p.v2.z);
    let n = i32(p.v0.z + 0.5);
    let size = n + 1;
    let uv = clamp((c - domain_min) * inv_span, vec3<f32>(0.0), vec3<f32>(1.0));
    let scaled = uv * f32(n);
    let base = vec3<i32>(floor(scaled));
    let f = scaled - vec3<f32>(base);
    let c000 = lut_fetch(base.x, base.y, base.z, size);
    let c111 = lut_fetch(min(base.x + 1, n), min(base.y + 1, n), min(base.z + 1, n), size);
    var res = vec3<f32>(0.0);
    if (f.x > f.y) {
        if (f.y > f.z) {
            let c100 = lut_fetch(min(base.x + 1, n), base.y, base.z, size);
            let c110 = lut_fetch(min(base.x + 1, n), min(base.y + 1, n), base.z, size);
            res = c000 * (1.0 - f.x) + c100 * (f.x - f.y) + c110 * (f.y - f.z) + c111 * f.z;
        } else if (f.x > f.z) {
            let c100 = lut_fetch(min(base.x + 1, n), base.y, base.z, size);
            let c101 = lut_fetch(min(base.x + 1, n), base.y, min(base.z + 1, n), size);
            res = c000 * (1.0 - f.x) + c100 * (f.x - f.z) + c101 * (f.z - f.y) + c111 * f.y;
        } else {
            let c001 = lut_fetch(base.x, base.y, min(base.z + 1, n), size);
            let c101 = lut_fetch(min(base.x + 1, n), base.y, min(base.z + 1, n), size);
            res = c000 * (1.0 - f.z) + c001 * (f.z - f.x) + c101 * (f.x - f.y) + c111 * f.y;
        }
    } else {
        if (f.z > f.y) {
            let c001 = lut_fetch(base.x, base.y, min(base.z + 1, n), size);
            let c011 = lut_fetch(base.x, min(base.y + 1, n), min(base.z + 1, n), size);
            res = c000 * (1.0 - f.z) + c001 * (f.z - f.y) + c011 * (f.y - f.x) + c111 * f.x;
        } else if (f.z > f.x) {
            let c010 = lut_fetch(base.x, min(base.y + 1, n), base.z, size);
            let c011 = lut_fetch(base.x, min(base.y + 1, n), min(base.z + 1, n), size);
            res = c000 * (1.0 - f.y) + c010 * (f.y - f.z) + c011 * (f.z - f.x) + c111 * f.x;
        } else {
            let c010 = lut_fetch(base.x, min(base.y + 1, n), base.z, size);
            let c110 = lut_fetch(min(base.x + 1, n), min(base.y + 1, n), base.z, size);
            res = c000 * (1.0 - f.y) + c010 * (f.y - f.x) + c110 * (f.x - f.z) + c111 * f.z;
        }
    }
    let sampled = clamp(res, vec3<f32>(0.0), vec3<f32>(1.0));
    let mixed = mix(c, sampled, p.v0.w);
    dst[id.y * w + id.x] = pack_rgb(mixed);
}
"""
    )


GRAIN = (
    _struct(3)
    + """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read_write> dst: array<u32>;
@group(0) @binding(2) var<uniform> p: P;

fn grain_hash(cell: vec2<i32>, seed: u32) -> vec4<f32> {
    var v = vec4<u32>(bitcast<u32>(cell.x), bitcast<u32>(cell.y), seed, 0x9e3779b9u) * 1664525u + 1013904223u;
    v.x += v.y * v.w;
    v.y += v.z * v.x;
    v.z += v.x * v.y;
    v.w += v.y * v.z;
    v ^= v >> vec4<u32>(16u);
    v.x += v.y * v.w;
    v.y += v.z * v.x;
    v.z += v.x * v.y;
    v.w += v.y * v.z;
    return vec4<f32>(v >> vec4<u32>(8u)) / 16777216.0;
}

fn grain_layer(p: vec2<f32>, cell: f32, seed: u32) -> f32 {
    const LAYER_STD: f32 = 0.4018;
    let size = max(cell, 1.0);
    let q = p / size;
    let base = vec2<i32>(floor(q));
    var sum = 0.0;
    for (var y = -1; y <= 1; y = y + 1) {
        for (var x = -1; x <= 1; x = x + 1) {
            let n = base + vec2<i32>(x, y);
            let h = grain_hash(n, seed);
            let offset = q - vec2<f32>(n) - h.xy;
            let radius = 0.75 + 0.25 * h.z;
            let falloff = max(1.0 - dot(offset, offset) / (radius * radius), 0.0);
            sum += (h.w * 2.0 - 1.0) * falloff * falloff;
        }
    }
    return sum * min(cell, 1.0) / LAYER_STD;
}

fn grain_clumps(p: vec2<f32>, cell: f32, seed: u32) -> f32 {
    let size = max(cell, 1.0);
    let q = p / size;
    let i = vec2<i32>(floor(q));
    let f = smoothstep(vec2<f32>(0.0), vec2<f32>(1.0), fract(q));
    let a = grain_hash(i, seed).x;
    let b = grain_hash(i + vec2<i32>(1, 0), seed).x;
    let c = grain_hash(i + vec2<i32>(0, 1), seed).x;
    let d = grain_hash(i + vec2<i32>(1, 1), seed).x;
    return (mix(mix(a, b, f.x), mix(c, d, f.x), f.y) * 2.0 - 1.0) * min(cell, 1.0);
}

fn grain_octave(p: vec2<f32>, cell: f32, roughness: f32, seed: u32) -> f32 {
    let fine = grain_layer(p, cell, seed * 3u);
    let coarse = grain_layer(p, cell * 2.3, seed * 3u + 1u);
    let clumps = grain_clumps(p, cell * 4.0, seed * 3u + 2u);
    let layered = (fine + 0.7 * roughness * coarse) * (1.0 + 0.9 * roughness * clumps);
    let r2 = roughness * roughness;
    return layered / sqrt((1.0 + 0.49 * r2) * (1.0 + 0.149 * r2));
}

fn film_grain(p: vec2<f32>, cell: f32, scale: f32, roughness: f32) -> f32 {
    let level = log2(cell);
    let base = floor(level);
    let t = level - base;
    let seed = u32(i32(base) + 64);
    let a = grain_octave(p, exp2(base) * scale, roughness, seed);
    let b = grain_octave(p, exp2(base + 1.0) * scale, roughness, seed + 1u);
    return (a * (1.0 - t) + b * t) / sqrt((1.0 - t) * (1.0 - t) + t * t);
}

@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
    let w = u32(p.v0.x);
    let h = u32(p.v0.y);
    if (id.x >= w || id.y >= h) { return; }
    let base = unpack_rgb(src[id.y * w + id.x]);
    let coord = vec2<f32>(
        p.v1.x + f32(id.x) + 0.5 - p.v0.z * 0.5,
        p.v1.y + f32(id.y) + 0.5 - p.v0.w * 0.5,
    );
    let noise = film_grain(coord, p.v1.z, p.v1.w, p.v2.x);
    let luma = clamp(luma3(base), 0.0005, 0.9995);
    let strength = p.v2.y;
    var delta = 0.0;
    if (p.v2.z > 0.5) {
        let response = smoothstepf(0.04, 0.22, luma) * pow(luma, 0.6)
            * (1.0 - 0.25 * smoothstepf(0.92, 1.0, luma));
        delta = noise * strength * response * 0.12;
    } else {
        let grained = luma / (luma + (1.0 - luma) * exp(-noise * strength));
        delta = grained - luma;
    }
    dst[id.y * w + id.x] = pack_rgb(base + vec3<f32>(delta));
}
"""
)


def _down_chain(size: tuple[int, int], limit: int) -> list[tuple[int, int]]:
    levels = [size]
    w, h = size
    while len(levels) < limit:
        dw, dh = (w + 1) // 2, (h + 1) // 2
        if dw < 2 or dh < 2:
            break
        levels.append((dw, dh))
        w, h = dw, dh
    return levels


# --- контекст устройства ---------------------------------------------------


class _Runner:
    """Одно устройство wgpu на процесс, пайплайны и кэш геометрий."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.unavailable = False
        self.last_error: str | None = None
        self._wgpu: Any = None
        self.device: Any = None
        self.adapter: Any = None
        self._pipelines: dict[str, Any] = {}
        self._geometries: OrderedDict[tuple[int, int, int, int], _Geometry] = OrderedDict()
        try:
            self._init()
        except Exception as exc:  # noqa: BLE001 — без GPU просто отключаемся
            self.unavailable = True
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._release()

    @property
    def active(self) -> bool:
        return (not self.unavailable) and self.device is not None

    def _init(self) -> None:
        wgpu = _wgpu()
        self._wgpu = wgpu

        async def create():
            adapters = await wgpu.gpu.enumerate_adapters_async()
            hardware = []
            for adapter in adapters:
                info = adapter.info
                kind = info["adapter_type"]
                backend = info["backend_type"]
                if kind in ("CPU", "Fallback"):
                    continue
                if backend not in ("Vulkan", "D3D12", "Metal"):
                    continue
                hardware.append(adapter)
            if not hardware:
                raise RuntimeError("нет аппаратного GPU-адаптера (Vulkan/D3D12/Metal)")
            hardware.sort(key=lambda a: 0 if a.info["adapter_type"] == "DiscreteGPU" else 1)
            chosen = hardware[0]
            limits = dict(chosen.limits)
            device = await chosen.request_device_async(label="fotokor-effects", required_limits=limits)
            return chosen, device

        self.adapter, self.device = asyncio.run(create())
        device = self.device
        definitions = {
            "prefilter": PRELUDE + PREFILTER,
            "down": PRELUDE + _down_wgsl(),
            "collapse_up": PRELUDE + _collapse_up_wgsl(),
            "aperture": PRELUDE + _aperture_wgsl(),
            "flare_source": PRELUDE + _flare_source_wgsl(),
            "flare_compose": PRELUDE + _flare_compose_wgsl(),
            "compose": PRELUDE + _compose_wgsl(),
            "lut": PRELUDE + _lut_wgsl(),
            "grain": PRELUDE + GRAIN,
        }
        for name, code in definitions.items():
            module = device.create_shader_module(code=code, label=name)
            self._pipelines[name] = device.create_compute_pipeline(
                layout="auto", compute={"module": module, "entry_point": "main"}, label=name,
            )

    def _release(self) -> None:
        self._geometries.clear()
        self._pipelines.clear()
        self.device = None
        self.adapter = None

    def fail(self, exc: BaseException) -> None:
        with self._lock:
            self.last_error = f"{type(exc).__name__}: {exc}"
            # Ошибка устройства (потеря контекста, сбой компиляции) — уходим
            # на numpy до конца жизни процесса; геометрии освобождаем.
            self.unavailable = True
            self._release()

    def _geometry(self, src_size: tuple[int, int], out_size: tuple[int, int]) -> "_Geometry":
        key = (src_size[0], src_size[1], out_size[0], out_size[1])
        geometry = self._geometries.get(key)
        if geometry is not None:
            self._geometries.move_to_end(key)
            return geometry
        geometry = _Geometry(self, src_size, out_size)
        self._geometries[key] = geometry
        while len(self._geometries) > _MAX_GEOMETRIES:
            self._geometries.popitem(last=False)
        return geometry

    def run(
        self,
        rgb: np.ndarray,
        *,
        light_source: np.ndarray | None,
        origin: tuple[int, int],
        full_size: tuple[int, int] | None,
        glow: float,
        halation: float,
        flares: float,
        lut: Any,
        lut_strength: float,
        grain_amount: float,
        grain_size: float,
        grain_roughness: float,
        grain_film: bool,
    ) -> np.ndarray:
        with self._lock:
            return self._run_locked(
                rgb, light_source=light_source, origin=origin, full_size=full_size,
                glow=glow, halation=halation, flares=flares,
                lut=lut, lut_strength=lut_strength,
                grain_amount=grain_amount, grain_size=grain_size,
                grain_roughness=grain_roughness, grain_film=grain_film,
            )

    def _run_locked(
        self,
        rgb: np.ndarray,
        *,
        light_source: np.ndarray | None,
        origin: tuple[int, int],
        full_size: tuple[int, int] | None,
        glow: float,
        halation: float,
        flares: float,
        lut: Any,
        lut_strength: float,
        grain_amount: float,
        grain_size: float,
        grain_roughness: float,
        grain_film: bool,
    ) -> np.ndarray | None:
        out_h, out_w = rgb.shape[:2]
        glow = float(np.clip(glow, 0.0, 1.0))
        halation = float(np.clip(halation, 0.0, 1.0))
        flares = float(np.clip(flares, 0.0, 1.0))
        lut_strength = float(np.clip(lut_strength, 0.0, 1.0))
        grain_amount = float(np.clip(grain_amount, 0.0, 1.0))
        want_bloom = glow > 0.0 or halation > 0.0
        want_flare = flares > 0.0
        want_light = want_bloom or want_flare
        want_lut = lut is not None and lut_strength > 0.0
        want_grain = grain_amount > 0.0
        if not (want_light or want_lut or want_grain):
            return None

        if want_light:
            source = rgb if light_source is None else light_source
            src_h, src_w = source.shape[:2]
            if light_source is None:
                # Кадр целиком: карты света строятся по самому обработанному кадру.
                full_w, full_h = out_w, out_h
                origin = (0, 0)
            else:
                # Кроп 100 %: карты строятся по целому кадру, uv — по его размеру.
                full_w, full_h = full_size if full_size is not None else (out_w, out_h)
        else:
            source = rgb
            src_w, src_h = out_w, out_h
            full_w, full_h = full_size if full_size is not None else (out_w, out_h)

        geometry = self._geometry((src_w, src_h), (out_w, out_h))
        if geometry.bw < 4 or geometry.bh < 4:
            # Слишком крошечные карты для каскада — отдаём numpy.
            return None

        device = self.device
        queue = device.queue

        # Загрузка кадра на GPU: RGBA8-буферы, как в шейдерах.
        rgba = geometry.rgba_out
        rgba[..., :3] = rgb
        rgba[..., 3] = 255
        queue.write_buffer(geometry.full0, 0, rgba)
        if want_light and geometry.whole is not geometry.full0:
            rgba_whole = geometry.rgba_whole
            rgba_whole[..., :3] = source
            rgba_whole[..., 3] = 255
            queue.write_buffer(geometry.whole, 0, rgba_whole)

        encoder = device.create_command_encoder()
        current = 0  # 0 = full0, 1 = full1; вход всегда лежит в full0

        def dispatch(pipeline_name: str, bind_group, width: int, height: int) -> None:
            cpass = encoder.begin_compute_pass()
            cpass.set_pipeline(self._pipelines[pipeline_name])
            cpass.set_bind_group(0, bind_group)
            cpass.dispatch_workgroups((width + 7) // 8, (height + 7) // 8, 1)
            cpass.end()

        # --- карты света --------------------------------------------------
        if want_light:
            glow_cut = 0.75 + (0.08 - 0.75) * glow
            hal_cut = 0.45 + 0.43 * (1.0 - halation)
            flare_cut = 0.94 + (0.72 - 0.94) * flares
            hal_range = max(1.5 - hal_cut, 0.1) * 0.6
            queue.write_buffer(
                geometry.prefilter_params, 0,
                _pack_vec4s(
                    geometry.bw, geometry.bh, src_w, src_h,
                    glow, halation, flares, 1.0 if want_flare else 0.0,
                    glow_cut, hal_cut, flare_cut, hal_range,
                ),
            )
            dispatch("prefilter", geometry.prefilter_bg, geometry.bw, geometry.bh)

            if want_bloom:
                geometry.run_quad_down(geometry.bloom_down, dispatch)
                geometry.update_bloom_weights(queue, halation)
                for step in geometry.bloom_collapse:
                    dispatch("collapse_up", step.bg, *step.size)

            if want_flare:
                geometry.run_quad_down(geometry.flare_down, dispatch)
                dispatch("flare_source", geometry.flare_source_bg, geometry.bw2, geometry.bh2)
                geometry.run_quad_down(geometry.points_down, dispatch)
                for step in geometry.glare_collapse:
                    dispatch("collapse_up", step.bg, *step.size)
                for aperture in geometry.apertures:
                    dispatch("aperture", aperture.bg, *aperture.size)
                dispatch("flare_compose", geometry.flare_compose_bg, geometry.bw2, geometry.bh2)

            queue.write_buffer(
                geometry.compose_params, 0,
                _pack_vec4s(
                    out_w, out_h, geometry.bw, geometry.bh,
                    geometry.bw2, geometry.bh2, glow, halation,
                    flares, origin[0], origin[1], full_w,
                    full_h,
                ),
            )
            dispatch("compose", geometry.compose_bg, out_w, out_h)
            current = 1  # compose всегда пишет в full1

        # --- LUT ----------------------------------------------------------
        if want_lut:
            geometry.ensure_lut(lut)
            n = int(lut.size)
            dmin = tuple(float(v) for v in lut.domain_min)
            dmax = tuple(float(v) for v in lut.domain_max)
            span = [max(dmax[i] - dmin[i], 1e-6) for i in range(3)]
            queue.write_buffer(
                geometry.lut_params, 0,
                _pack_vec4s(
                    out_w, out_h, n - 1, lut_strength,
                    dmin[0], dmin[1], dmin[2], 0.0,
                    1.0 / span[0], 1.0 / span[1], 1.0 / span[2], 0.0,
                ),
            )
            if current == 0:
                dispatch("lut", geometry.lut_bg_01, out_w, out_h)
                current = 1
            else:
                dispatch("lut", geometry.lut_bg_10, out_w, out_h)
                current = 0

        # --- зерно --------------------------------------------------------
        if want_grain:
            ref_short = max(1.0, float(min(full_w, full_h)))
            scale = max(0.1, ref_short / 1080.0)
            cell = 0.243 * 2.0 ** (float(np.clip(grain_size, 0.0, 1.0)) * 100.0 / 60.0)
            strength = grain_amount * 100.0 / 250.0
            queue.write_buffer(
                geometry.grain_params, 0,
                _pack_vec4s(
                    out_w, out_h, full_w, full_h,
                    origin[0], origin[1], cell, scale,
                    float(np.clip(grain_roughness, 0.0, 1.0)), strength,
                    1.0 if grain_film else 0.0,
                ),
            )
            if current == 0:
                dispatch("grain", geometry.grain_bg_01, out_w, out_h)
                current = 1
            else:
                dispatch("grain", geometry.grain_bg_10, out_w, out_h)
                current = 0

        queue.submit([encoder.finish()])
        final_buffer = geometry.full1 if current == 1 else geometry.full0
        raw = bytes(queue.read_buffer(final_buffer, 0, out_w * out_h * 4))
        pixels = np.frombuffer(raw, dtype=np.uint8).reshape(out_h, out_w, 4)
        return pixels[..., :3].copy()


# --- геометрия одного размера кадра ----------------------------------------


class _Geometry:
    """Буферы, bind groups и параметры для пары (размер источника, размер кадра)."""

    def __init__(self, runner: _Runner, src_size: tuple[int, int], out_size: tuple[int, int]) -> None:
        self.runner = runner
        self.device = runner.device
        src_w, src_h = src_size
        out_w, out_h = out_size
        self.out_w, self.out_h = out_w, out_h
        self.src_w, self.src_h = src_w, src_h
        self.bw, self.bh = _base_size(src_size[0], src_size[1])
        self.bw2, self.bh2 = (self.bw + 1) // 2, (self.bh + 1) // 2

        wgpu = runner._wgpu
        self._storage = wgpu.BufferUsage.STORAGE
        self._copy_dst = wgpu.BufferUsage.COPY_DST
        self._copy_src = wgpu.BufferUsage.COPY_SRC
        self._uniform = wgpu.BufferUsage.UNIFORM

        self.full0 = self._full_buffer(out_w, out_h)
        self.full1 = self._full_buffer(out_w, out_h)
        self.whole = self.full0 if (src_size == out_size) else self._full_buffer(src_w, src_h)
        self.rgba_out = np.empty((out_h, out_w, 4), np.uint8)
        self.rgba_whole = self.rgba_out if self.whole is self.full0 else np.empty((src_h, src_w, 4), np.uint8)

        # Карты свечения/ореола: уровни + две рабочие «стопки» для collapse.
        bloom_dims = _down_chain((self.bw, self.bh), len(GLOW_WEIGHTS))
        self.bloom_levels = [(self._map_buffer(size), size) for size in bloom_dims]
        self.bloom_acc = [self._map_buffer((self.bw, self.bh)), self._map_buffer((self.bw, self.bh))]
        self.bloom_down = self._build_downs(self.bloom_levels)
        self.bloom_result, self.bloom_collapse = self._build_collapse(
            self.bloom_levels, self.bloom_acc, GLOW_WEIGHTS, _halation_profile(1.0),
        )

        # Блики: уровни префильтра, surround, точки, глер, апертуры, карта.
        flare_dims = _down_chain((self.bw, self.bh), SURROUND_LEVEL + 1)
        self.flare_levels = [(self._map_buffer(size), size) for size in flare_dims]
        self.flare_down = self._build_downs(self.flare_levels)
        self.weighted_flare = self._map_buffer((self.bw2, self.bh2))
        surround_buffer, surround_size = self.flare_levels[min(SURROUND_LEVEL, len(self.flare_levels) - 1)]
        flare0_size = self.flare_levels[0][1]
        flare_source_params = self._uniform_buffer(2)
        self._write_params(
            flare_source_params,
            [flare0_size[0], flare0_size[1], surround_size[0], surround_size[1],
             self.bw2, self.bh2, 0.0, 0.0],
        )
        self.flare_source_bg = self._bind_group("flare_source", [
            self.flare_levels[0][0], surround_buffer, self.weighted_flare, flare_source_params,
        ])

        point_dims = _down_chain((self.bw2, self.bh2), len(GLARE_WEIGHTS))
        self.points_levels = [
            (self.weighted_flare if index == 0 else self._map_buffer(size), size)
            for index, size in enumerate(point_dims)
        ]
        self.points_down = self._build_downs(self.points_levels)
        self.glare_acc = [self._map_buffer((self.bw2, self.bh2)), self._map_buffer((self.bw2, self.bh2))]
        self.glare_result, self.glare_collapse = self._build_collapse(
            self.points_levels, self.glare_acc, GLARE_WEIGHTS, (0.0,) * len(GLARE_WEIGHTS),
        )

        self.apertures = []
        ap_buffers = []
        ap_sizes = []
        for level in range(1, APERTURE_LEVELS + 1):
            src_buffer, src_dim = self.points_levels[min(level, len(self.points_levels) - 1)]
            dst = self._map_buffer(src_dim)
            params = self._uniform_buffer(1)
            self._write_params(params, [src_dim[0], src_dim[1]])
            bg = self._bind_group("aperture", [src_buffer, dst, params])
            self.apertures.append(_SimpleBind(bg, src_dim))
            ap_buffers.append(dst)
            ap_sizes.append(src_dim)

        self.flare_map = self._map_buffer((self.bw2, self.bh2))
        flare_compose_params = self._uniform_buffer(3)
        self._write_params(
            flare_compose_params,
            [
                self.bw2, self.bh2, self.bw / float(self.bh),
                ap_sizes[0][0], ap_sizes[0][1], ap_sizes[1][0], ap_sizes[1][1],
                ap_sizes[2][0], ap_sizes[2][1], ap_sizes[3][0], ap_sizes[3][1],
            ],
        )
        self.flare_compose_bg = self._bind_group(
            "flare_compose", [self.glare_result, *ap_buffers, self.flare_map, flare_compose_params],
        )

        # Префильтр.
        self.bloom0 = self.bloom_levels[0][0]
        self.flare0 = self.flare_levels[0][0]
        self.prefilter_params = self._uniform_buffer(3)
        self.prefilter_bg = self._bind_group(
            "prefilter", [self.whole, self.bloom0, self.flare0, self.prefilter_params],
        )

        # Композиция света: full0 -> full1.
        self.compose_params = self._uniform_buffer(4)
        self.compose_bg = self._bind_group(
            "compose", [self.full0, self.bloom_result, self.flare_map, self.full1, self.compose_params],
        )

        # LUT и зерно: варианты 0->1 и 1->0 (пинг-понг между full0 и full1).
        self.lut_params = self._uniform_buffer(3)
        self.lut_table = self._buffer(16, self._storage | self._copy_dst, b"\x00" * 16)
        self.lut_obj = None
        self.lut_bg_01 = self._bind_group("lut", [self.full0, self.lut_table, self.full1, self.lut_params])
        self.lut_bg_10 = self._bind_group("lut", [self.full1, self.lut_table, self.full0, self.lut_params])
        self.grain_params = self._uniform_buffer(3)
        self.grain_bg_01 = self._bind_group("grain", [self.full0, self.full1, self.grain_params])
        self.grain_bg_10 = self._bind_group("grain", [self.full1, self.full0, self.grain_params])

    # --- выделение и запись -------------------------------------------------

    def _buffer(self, size: int, usage: int, data: bytes | None = None):
        device = self.device
        size = max(16, (int(size) + 15) // 16 * 16)
        if data is not None:
            if len(data) < size:
                data = data + b"\x00" * (size - len(data))
            return device.create_buffer_with_data(data=data, usage=usage)
        return device.create_buffer(size=size, usage=usage)

    def _full_buffer(self, width: int, height: int):
        return self._buffer(width * height * 4, self._storage | self._copy_dst | self._copy_src)

    def _map_buffer(self, size: tuple[int, int]):
        return self._buffer(size[0] * size[1] * 16, self._storage | self._copy_dst)

    def _uniform_buffer(self, n_vec4: int):
        return self._buffer(n_vec4 * 16, self._uniform | self._copy_dst, b"\x00" * (n_vec4 * 16))

    def _write_params(self, buffer, values: list[float]) -> None:
        self.device.queue.write_buffer(buffer, 0, _pack_vec4s(*values))

    def _bind_group(self, pipeline_name: str, buffers: list):
        pipeline = self.runner._pipelines[pipeline_name]
        layout = pipeline.get_bind_group_layout(0)
        return self.device.create_bind_group(
            layout=layout,
            entries=[
                {"binding": index, "resource": {"buffer": buffer, "offset": 0, "size": buffer.size}}
                for index, buffer in enumerate(buffers)
            ],
        )

    def _build_downs(self, levels: list[tuple[Any, tuple[int, int]]]) -> list[tuple[Any, tuple[int, int]]]:
        result = []
        for index in range(len(levels) - 1):
            src = levels[index][0]
            src_size = levels[index][1]
            dst, dst_size = levels[index + 1]
            params = self._uniform_buffer(1)
            self._write_params(params, [src_size[0], src_size[1], dst_size[0], dst_size[1]])
            result.append((_SimpleBind(self._bind_group("down", [src, dst, params]), dst_size)))
        return result

    def run_quad_down(self, downs: list, dispatch) -> None:
        for item in downs:
            dispatch("down", item.bg, *item.size)

    def _build_collapse(
        self,
        levels: list[tuple[Any, tuple[int, int]]],
        acc: list,
        rgb_weights: tuple[float, ...],
        alpha_weights: tuple[float, ...],
    ):
        count = len(levels)
        if count < 2:
            raise RuntimeError("нужен хотя бы один уровень пирамиды")
        steps = []
        prev_buffer, prev_size = levels[count - 1]
        acc_index = 0
        for k in range(count - 2, -1, -1):
            fine_buffer, fine_size = levels[k]
            out_buffer = acc[acc_index]
            first = k == count - 2
            coarse_rgb = sum(rgb_weights[count - 1:]) if first else 1.0
            coarse_a = sum(alpha_weights[count - 1:]) if first else 1.0
            params = self._uniform_buffer(2)
            values = [
                fine_size[0], fine_size[1], prev_size[0], prev_size[1],
                rgb_weights[k], alpha_weights[k], coarse_rgb, coarse_a,
            ]
            self._write_params(params, values)
            bg = self._bind_group("collapse_up", [fine_buffer, prev_buffer, out_buffer, params])
            steps.append(_CollapseStep(bg, fine_size, params, k))
            prev_buffer, prev_size = out_buffer, fine_size
            acc_index ^= 1
        return prev_buffer, steps

    def update_bloom_weights(self, queue, halation: float) -> None:
        profile = _halation_profile(halation)
        count = len(self.bloom_levels)
        for step in self.bloom_collapse:
            k = step.fine_index
            first = k == count - 2
            coarse_rgb = sum(GLOW_WEIGHTS[count - 1:]) if first else 1.0
            coarse_a = sum(profile[count - 1:]) if first else 1.0
            queue.write_buffer(
                step.params, 16,
                _pack_vec4s(GLOW_WEIGHTS[k], profile[k], coarse_rgb, coarse_a),
            )

    def ensure_lut(self, lut) -> None:
        if self.lut_obj is lut:
            return
        table = np.asarray(lut.table, dtype=np.float32)
        self.lut_table = self._buffer(
            len(table) * 4, self._storage | self._copy_dst, np.ascontiguousarray(table).tobytes(),
        )
        self.lut_bg_01 = self._bind_group("lut", [self.full0, self.lut_table, self.full1, self.lut_params])
        self.lut_bg_10 = self._bind_group("lut", [self.full1, self.lut_table, self.full0, self.lut_params])
        self.lut_obj = lut


class _SimpleBind:
    __slots__ = ("bg", "size")

    def __init__(self, bg, size: tuple[int, int]) -> None:
        self.bg = bg
        self.size = size


class _CollapseStep:
    __slots__ = ("bg", "size", "params", "fine_index")

    def __init__(self, bg, size, params, fine_index) -> None:
        self.bg = bg
        self.size = size
        self.params = params
        self.fine_index = fine_index


# --- публичный API ---------------------------------------------------------

_runner: _Runner | None = None
_runner_lock = threading.Lock()


def _get_runner() -> _Runner | None:
    global _runner
    if _runner is not None:
        return _runner if _runner.active else None
    with _runner_lock:
        if _runner is None:
            _runner = _Runner()
        return _runner if _runner.active else None


def available() -> bool:
    """Есть ли рабочий GPU-контекст (для тестов и диагностики)."""
    return _get_runner() is not None


def reset() -> None:
    """Сбрасывает контекст и кэш геометрий (для тестов и смены настроек)."""
    global _runner
    with _runner_lock:
        if _runner is not None:
            _runner._release()
        _runner = None


def last_error() -> str | None:
    return None if _runner is None else _runner.last_error


def try_finish(
    rgb: np.ndarray,
    *,
    light_source: np.ndarray | None = None,
    origin: tuple[int, int] = (0, 0),
    full_size: tuple[int, int] | None = None,
    glow: float = 0.0,
    halation: float = 0.0,
    flares: float = 0.0,
    lut: Any = None,
    lut_strength: float = 1.0,
    grain_amount: float = 0.0,
    grain_size: float = 0.25,
    grain_roughness: float = 0.5,
    grain_film: bool = False,
) -> np.ndarray | None:
    """Обрабатывает кадр на GPU; None — нужно считать numpy-версией.

    ``lut`` — объект `CubeLut` (size/table/domain_min/domain_max). Если на
    машине нет аппаратного адаптера, пакета wgpu или шейдер упал, возвращает
    None без исключения; вызывающая сторона остаётся на `film_effects`.
    """
    if os.environ.get(DISABLE_ENV, "").strip() not in ("", "0"):
        return None
    if not isinstance(rgb, np.ndarray) or rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3:
        return None
    if light_source is not None and (
        not isinstance(light_source, np.ndarray) or light_source.dtype != np.uint8
        or light_source.ndim != 3 or light_source.shape[2] != 3
    ):
        return None
    runner = _get_runner()
    if runner is None:
        return None
    try:
        return runner.run(
            rgb,
            light_source=light_source,
            origin=(int(origin[0]), int(origin[1])),
            full_size=None if full_size is None else (int(full_size[0]), int(full_size[1])),
            glow=glow,
            halation=halation,
            flares=flares,
            lut=lut,
            lut_strength=lut_strength,
            grain_amount=grain_amount,
            grain_size=grain_size,
            grain_roughness=grain_roughness,
            grain_film=grain_film,
        )
    except Exception as exc:  # noqa: BLE001 — любой сбой шейдера = fallback
        if runner is not None:
            print(f"[gpu_effects] fallback: {type(exc).__name__}: {exc}", file=sys.stderr)
            runner.fail(exc)
        return None
