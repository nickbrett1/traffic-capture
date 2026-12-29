"""Minimal HTTP surface for the recorder: /healthz, /retention.json, /status, /latest.jpg.

No framework, no build step: one ThreadingHTTPServer in the recorder process.
"""

from __future__ import annotations

import html
import json
import time
from datetime import UTC, datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from .recorder import Recorder

STATIC_DIR = Path(__file__).resolve().parent / "static"

# House theme: the tokens and base rules of ui-registry @nb/theme
# (http://ryzen:3012/r/theme.json?version=1.18.0), inlined verbatim so the
# page stays a single self-contained HTML document with no build step or
# external CSS fetch. Page-specific rules follow the theme rules.
STATUS_PAGE_CSS = """
:root{color-scheme:dark;--bg:#0b1220;--bg-raised:rgba(30,41,59,.72);--bg-sunken:rgba(2,6,16,.45);--bg-hover:rgba(51,65,85,.6);--bg-selected:#3b4a63;--bg-overlay:rgba(11,18,32,.95);--line:rgba(148,163,184,.16);--line-strong:rgba(148,163,184,.3);--ink:#e2e8f0;--ink-dim:#cbd5e1;--ink-muted:rgba(226,232,240,.62);--ink-faint:rgba(226,232,240,.42);--ink-strong:#f1f5f9;--accent:#38bdf8;--accent-soft:rgba(56,189,248,.16);--accent-line:rgba(56,189,248,.45);--accent-line-strong:rgba(56,189,248,.62);--ok:#34d399;--ok-bg:rgba(52,211,153,.18);--warn:#fb923c;--warn-bg:rgba(251,146,60,.18);--bad:#f87171;--bad-bg:rgba(248,113,113,.22);--neutral:#94a3b8;--neutral-bg:rgba(148,163,184,.16);--mark:#fcd34d;--mark-bg:rgba(252,211,77,.2);--safe-top:env(safe-area-inset-top,0px);--safe-right:env(safe-area-inset-right,0px);--safe-bottom:env(safe-area-inset-bottom,0px);--safe-left:env(safe-area-inset-left,0px);--tap:2rem;--radius:8px;--radius-sm:6px;--radius-pill:999px;--sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
html,body{background:var(--bg);-webkit-text-size-adjust:100%}
body{margin:0;font-family:var(--sans);font-size:13px;line-height:1.45;color:var(--ink);-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:2px}
img,svg,video,canvas,iframe,table{max-width:100%}
code,kbd,.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
code{font-size:.92em;background:var(--bg-sunken);border:1px solid var(--line);border-radius:4px;padding:0 4px}
::selection{background:rgba(125,211,252,.28)}
:focus-visible{outline:2px solid var(--accent);outline-offset:1px;border-radius:3px}
.micro{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-muted)}
.section-title{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--ink-muted);margin:16px 0 6px}
.lede{margin:0 0 4px;font-size:15px;font-weight:600;letter-spacing:-.005em;color:var(--ink)}
.sub-lede{margin:0 0 16px;color:var(--ink-muted);max-width:60ch}
.card{background:var(--bg-raised);border:1px solid var(--line);border-radius:var(--radius)}
.pill{display:inline-block;font-size:10px;font-weight:600;padding:1px 7px;border-radius:var(--radius-pill);white-space:nowrap;background:var(--neutral-bg);color:var(--neutral)}
.pill.ok{background:var(--ok-bg);color:var(--ok)}
.pill.warn{background:var(--warn-bg);color:var(--warn)}
.pill.bad{background:var(--bad-bg);color:var(--bad)}
.pill.info{background:var(--accent-soft);color:var(--accent)}
.hint{color:var(--ink-muted);font-size:11px}
.quiet{color:var(--ink-faint)}
.muted{color:var(--ink-muted)}
mark{background:var(--mark-bg);color:var(--mark);border-radius:2px;padding:0 1px}
@media (max-width:600px){body{font-size:12.5px}}
/* traffic-capture status page */
.topbar{position:sticky;top:0;z-index:10;background:var(--bg-overlay);border-bottom:1px solid var(--line);padding-top:var(--safe-top)}
.topbar .wrap{padding-top:10px;padding-bottom:10px}
.bar{display:flex;align-items:center;justify-content:space-between;gap:12px}
.wordmark{font-weight:600;letter-spacing:-.005em;color:var(--ink-strong)}
.wrap{max-width:68rem;margin:0 auto;padding:16px calc(16px + var(--safe-right)) calc(24px + var(--safe-bottom)) calc(16px + var(--safe-left))}
.stats{margin:0;width:100%}
.stats tr{border-bottom:1px solid var(--line)}
.stats tr:last-child{border-bottom:0}
.stats th{text-align:left;padding:8px 12px;width:15rem;vertical-align:baseline;font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-muted)}
.stats td{padding:8px 12px 8px 0;color:var(--ink);font-variant-numeric:tabular-nums}
.stats td.val{font-family:var(--mono);font-size:12px}
.still{padding:10px}
.still button.zoom{display:block;position:relative;width:100%;padding:0;border:0;background:none;cursor:zoom-in;font:inherit;color:inherit;text-align:left;-webkit-tap-highlight-color:transparent}
.still img{display:block;width:100%;height:auto;border-radius:var(--radius-sm);border:1px solid var(--line)}
.still button.zoom::after{content:"\u26f6 full screen";position:absolute;right:10px;bottom:10px;font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;padding:2px 7px;border-radius:var(--radius-pill);background:rgba(11,18,32,.72);color:var(--ink);border:1px solid var(--line-strong);pointer-events:none}
.still .empty{padding:16px;color:var(--ink-muted)}
.hero{padding:14px 16px;margin-top:12px;border-color:var(--accent-line);background:linear-gradient(180deg,var(--accent-soft),transparent 70%),var(--bg-raised)}
.hero-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:8px}
.hero-pct{font-size:22px;font-weight:700;letter-spacing:-.02em;color:var(--ink-strong);font-variant-numeric:tabular-nums}
.hero-pct.ok{color:var(--ok)}
.pbar{display:block;width:100%;height:14px;border-radius:999px;background:var(--bg-sunken);border:1px solid var(--line);overflow:hidden}
.pbar>i{display:block;height:100%;background:var(--accent);border-radius:999px}
.pbar.ok>i{background:var(--ok)}
.hero-line{margin-top:10px;font-family:var(--mono);font-size:12px;color:var(--ink-dim)}
.fs{position:fixed;inset:0;z-index:100;background:#000;display:flex;align-items:center;justify-content:center;cursor:zoom-out;padding:calc(8px + var(--safe-top)) calc(8px + var(--safe-right)) calc(8px + var(--safe-bottom)) calc(8px + var(--safe-left))}
.fs[hidden]{display:none}
.fs img{display:block;max-width:100%;max-height:100%;width:auto;height:auto;object-fit:contain;border:0;border-radius:0}
.fs .close{position:absolute;top:calc(8px + var(--safe-top));right:calc(8px + var(--safe-right));min-width:var(--tap);min-height:var(--tap);border-radius:var(--radius-pill);border:1px solid var(--line-strong);background:rgba(11,18,32,.72);color:var(--ink);font-size:16px;line-height:1;cursor:pointer}
.fs .close:hover{background:var(--bg-hover)}
body.fs-open{overflow:hidden}
footer{padding-top:4px}
@media (max-width:600px){.stats th{display:block;width:auto;padding:8px 12px 0}.stats td{display:block;padding:0 12px 8px}}
"""

# Additional rules for the /reorient camera page; STATUS_PAGE_CSS is prepended.
REORIENT_PAGE_CSS = """
.reo-head{padding:12px 14px;margin-bottom:12px}
.reo-readout{display:flex;align-items:baseline;flex-wrap:wrap;gap:10px}
.reo-drift{font-size:22px;font-weight:700;letter-spacing:-.02em;color:var(--ink-strong);font-variant-numeric:tabular-nums}
.reo-drift.ok{color:var(--ok)}
.reo-drift.bad{color:var(--bad)}
.reo-hint{margin:8px 0 0;font-size:13px;color:var(--ink-dim);min-height:1.4em}
.reo-stage{padding:10px;margin-bottom:12px}
.reo-canvas-wrap{position:relative}
.reo-canvas-wrap canvas{display:block;width:100%;height:auto;border-radius:var(--radius-sm);border:1px solid var(--line);background:#000}
.reo-empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--ink-muted);background:rgba(2,6,16,.55);border-radius:var(--radius-sm);padding:16px;text-align:center}
.reo-empty[hidden]{display:none}
.reo-controls{display:flex;flex-wrap:wrap;align-items:center;gap:10px 12px;padding:10px 4px 2px}
.reo-blend{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-muted)}
.reo-controls input[type=range]{flex:1 1 180px;accent-color:var(--accent)}
.reo-blend-box{display:inline-flex;align-items:center;gap:10px;flex:1 1 240px}
.reo-blend-box[hidden]{display:none}
.reo-select{min-height:var(--tap);padding:0 10px;border-radius:var(--radius-pill);border:1px solid var(--line-strong);background:var(--bg-raised);color:var(--ink);font:inherit;font-size:12px}
.reo-toggle{display:inline-flex;align-items:center;gap:6px;color:var(--ink-dim);font-size:12px}
.btn{display:inline-flex;align-items:center;justify-content:center;min-height:var(--tap);padding:0 14px;border-radius:var(--radius-pill);border:1px solid var(--line-strong);background:var(--bg-raised);color:var(--ink);font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn:hover{background:var(--bg-hover);text-decoration:none}
.btn.primary{border-color:var(--accent-line-strong);background:var(--accent-soft);color:var(--accent)}
.reo-cta{width:auto;min-height:2.5rem;margin:12px 0 0;padding:10px 20px;border:1px solid var(--bad);border-radius:var(--radius-pill);background:var(--bad-bg);color:var(--bad);font-size:14px;font-weight:700;white-space:nowrap;box-shadow:0 0 0 2px rgba(248,113,113,.12)}
button.reo-cta{-webkit-appearance:none;appearance:none}
.reo-cta:hover{background:rgba(248,113,113,.32);text-decoration:none}
.reo-adopt{display:flex;flex-wrap:wrap;align-items:center;gap:10px 12px;padding:12px 14px;margin-bottom:12px}
.reo-adopt p{margin:0;font-size:13px;color:var(--ink-dim);flex:1 1 260px}
.reo-adopt-confirm{display:inline-flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:13px;color:var(--ink)}
.reo-adopt-confirm[hidden],.reo-adopt [hidden]{display:none}
.reo-adopt .btn.reo-cta{margin:0;min-height:var(--tap);font-size:13px;padding:0 14px;box-shadow:none}
.reo-adopt-result{flex:1 0 100%;margin:0;font-size:13px;color:var(--ok)}
.reo-fs{position:fixed;inset:0;z-index:100;background:#000;display:flex;flex-direction:column;padding:calc(8px + var(--safe-top)) calc(8px + var(--safe-right)) calc(8px + var(--safe-bottom)) calc(8px + var(--safe-left))}
.reo-fs[hidden]{display:none}
.reo-fs-stage{flex:1 1 auto;min-height:0;width:100%;display:flex;align-items:center;justify-content:center}
.reo-fs-stage canvas{display:block;max-width:100%;max-height:100%;width:auto;height:auto;border:0;border-radius:0;background:#000}
.reo-fs-bar{flex:0 0 auto;display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding-top:8px}
.reo-fs-bar .reo-controls{padding:2px 0 0;flex:1 1 260px}
.reo-fs-bar .btn{min-height:var(--tap)}
.guard-check-row{display:block;margin-top:12px}
.guard-check{white-space:nowrap}
@media (min-width:601px){.guard-check-row{display:inline-block;margin-top:0;margin-left:8px;vertical-align:middle}}
body.fs-open{overflow:hidden}
"""

# Self-contained client for /reorient (no build step, same-origin fetches only).
REORIENT_PAGE_SCRIPT = r"""
(function () {
  var statusUrl = '/reorient/status.json';
  var currentUrl = '/reorient/current.jpg';
  var baselineUrl = '/reorient/baseline.jpg';
  var canvas = document.getElementById('view');
  var ctx = canvas.getContext('2d');
  var blend = document.getElementById('blend');
  var blendVal = document.getElementById('blend-val');
  var marks = document.getElementById('marks');
  var pill = document.getElementById('state-pill');
  var driftEl = document.getElementById('drift');
  var metaEl = document.getElementById('meta');
  var hintEl = document.getElementById('hint');
  var modeEl = document.getElementById('mode-status');
  var emptyEl = document.getElementById('empty');
  var viewMode = document.getElementById('view-mode');
  var blendBox = document.getElementById('blend-box');
  var finishBtn = document.getElementById('finish');
  var adoptBtn = document.getElementById('adopt');
  var adoptConfirm = document.getElementById('adopt-confirm');
  var adoptYes = document.getElementById('adopt-yes');
  var adoptNo = document.getElementById('adopt-no');
  var adoptMsg = document.getElementById('adopt-result');
  var controls = document.getElementById('reo-controls');
  var fsToggle = document.getElementById('fs-toggle');
  var fsEl = document.getElementById('reo-fs');
  var fsStage = document.getElementById('reo-fs-stage');
  var fsBar = document.getElementById('reo-fs-bar');
  var fsExit = document.getElementById('reo-fs-exit');
  var canvasWrap = canvas.parentNode;
  var stageCard = canvasWrap ? canvasWrap.parentNode : null;
  var canvasAnchor = null;
  var controlsAnchor = null;
  var baseBust = 0;

  var state = null;
  var baseImg = new Image();
  var liveImg = new Image();
  var edgeCanvas = null;
  var liveLift = null;
  var liveLiftSrc = null;
  var baseReady = false;
  var liveReady = false;
  var loadedBaseHour = null;
  var pollTimer = null;
  var stopping = false;

  function fmtSigned(n) {
    n = Math.round(n || 0);
    return (n > 0 ? '+' : '') + n;
  }

  // Night frames are dark and low-contrast: stretch each frame's luminance
  // between its own 1% and 99.5% percentiles and lift the shadows (gamma) so
  // the live scene and the baseline edges stay readable after dark. Computed
  // at <= 960 px wide; cheap enough to redo once per incoming live frame.
  function liftCanvas(img) {
    var iw = img.naturalWidth || img.width;
    var ih = img.naturalHeight || img.height;
    if (!iw || !ih) return null;
    var scale = Math.min(1, 960 / iw);
    var w = Math.max(2, Math.round(iw * scale));
    var h = Math.max(2, Math.round(ih * scale));
    var off = document.createElement('canvas');
    off.width = w;
    off.height = h;
    var octx = off.getContext('2d');
    octx.drawImage(img, 0, 0, w, h);
    var d = octx.getImageData(0, 0, w, h).data;
    var hist = new Int32Array(256);
    var i, total = w * h, lum;
    for (i = 0; i < d.length; i += 4) {
      lum = Math.round(0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]);
      hist[lum]++;
    }
    function pct(p) {
      var target = total * p, acc = 0;
      for (var v = 0; v < 256; v++) {
        acc += hist[v];
        if (acc >= target) return v;
      }
      return 255;
    }
    var lo = pct(0.01), hi = Math.max(lo + 16, pct(0.995));
    // Build a 256-entry lookup: percentile stretch + shadow lift.
    var lut = new Uint8Array(256);
    for (i = 0; i < 256; i++) {
      var t = (i - lo) / (hi - lo);
      t = t < 0 ? 0 : t > 1 ? 1 : t;
      t = Math.pow(t, 0.72);
      lut[i] = Math.round(t * 255);
    }
    for (i = 0; i < d.length; i += 4) {
      d[i] = lut[d[i]];
      d[i + 1] = lut[d[i + 1]];
      d[i + 2] = lut[d[i + 2]];
    }
    octx.putImageData(new ImageData(new Uint8ClampedArray(d.buffer), w, h), 0, 0);
    return off;
  }

  // Sobel edge extraction from the baseline, drawn as a bright wireframe over
  // the live frame. Computed at <= 960 px wide once per baseline to stay cheap.
  // The edge threshold adapts to the frame's own gradient distribution so a
  // dark night baseline still yields a clean wireframe instead of noise or
  // nothing at all.
  function buildEdges(img) {
    var iw = img.naturalWidth || img.width;
    var ih = img.naturalHeight || img.height;
    if (!iw || !ih) return null;
    var scale = Math.min(1, 960 / iw);
    var w = Math.max(2, Math.round(iw * scale));
    var h = Math.max(2, Math.round(ih * scale));
    var off = document.createElement('canvas');
    off.width = w;
    off.height = h;
    var octx = off.getContext('2d');
    octx.drawImage(img, 0, 0, w, h);
    var src = octx.getImageData(0, 0, w, h);
    var d = src.data;
    var gray = new Float32Array(w * h);
    var i, j, p;
    for (i = 0, j = 0; i < d.length; i += 4, j++) {
      gray[j] = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
    }
    var mag = new Float32Array(w * h);
    var x, y, idx;
    for (y = 1; y < h - 1; y++) {
      for (x = 1; x < w - 1; x++) {
        idx = y * w + x;
        var gx = (gray[idx - w + 1] + 2 * gray[idx + 1] + gray[idx + w + 1]) -
                 (gray[idx - w - 1] + 2 * gray[idx - 1] + gray[idx + w - 1]);
        var gy = (gray[idx + w - 1] + 2 * gray[idx + w] + gray[idx + w + 1]) -
                 (gray[idx - w - 1] + 2 * gray[idx - w] + gray[idx - w + 1]);
        mag[idx] = Math.sqrt(gx * gx + gy * gy);
      }
    }
    // Adaptive threshold: keep roughly the strongest 8% of pixels (by gradient
    // magnitude) as edges, with a floor so flat/foggy frames do not fill up
    // with sensor noise. `hi` scales line opacity relative to the threshold.
    var hist = new Int32Array(128);
    var total = w * h;
    for (idx = 0; idx < total; idx++) {
      var hb = Math.floor(mag[idx] / 8);
      if (hb > 127) hb = 127;
      hist[hb]++;
    }
    function pctMag(p) {
      var target = total * p, acc = 0;
      for (var b = 0; b < 128; b++) {
        acc += hist[b];
        if (acc >= target) return b * 8;
      }
      return 127 * 8;
    }
    var thr = Math.max(24, pctMag(0.92));
    var hi = Math.max(thr + 8, pctMag(0.995));

    var out = octx.createImageData(w, h);
    var od = out.data;
    for (y = 1; y < h - 1; y++) {
      for (x = 1; x < w - 1; x++) {
        idx = y * w + x;
        var m = mag[idx];
        if (m <= thr) continue;
        p = idx * 4;
        // amber wireframe line
        od[p] = 252;
        od[p + 1] = 211;
        od[p + 2] = 77;
        var strength = Math.min(1, (m - thr) / (hi - thr));
        od[p + 3] = Math.min(255, 150 + Math.round(strength * 105));
        // dark halo on adjacent non-edge pixels so lines read on bright scenes
        var nb = [idx - 1, idx + 1, idx - w, idx + w];
        for (var k = 0; k < nb.length; k++) {
          var ni = nb[k];
          if (mag[ni] <= thr) {
            var q = ni * 4;
            if (od[q + 3] === 0) {
              od[q] = 4;
              od[q + 1] = 8;
              od[q + 2] = 16;
              od[q + 3] = 150;
            }
          }
        }
      }
    }
    octx.putImageData(out, 0, 0);
    return off;
  }

  function isTrusted(m) {
    return !!(m && m.matched && !m.ambiguous);
  }

  // A landmark the matcher could not fully trust (typically L1 at night: weak
  // score but a clear, unambiguous peak) still carries a useful offset. Surface
  // it as "tentative" guidance rather than hiding it.
  function isTentative(m) {
    return !!(m && !isTrusted(m) && !m.ambiguous &&
      (m.score || 0) >= 0.12 && (m.margin || 0) >= 0.02 && m.drift_px != null);
  }

  function drawMarks() {
    var lms = state.landmarks || {};
    var w = canvas.width;
    Object.keys(lms).forEach(function (name) {
      var m = lms[name];
      var ex = m.expected_x, ey = m.expected_y;
      var trusted = isTrusted(m);
      var tentative = isTentative(m);
      var cx = (trusted || tentative) ? m.x : ex;
      var cy = (trusted || tentative) ? m.y : ey;
      var ok = trusted && (m.drift_px || 0) <= (state.tolerance_px || 8);

      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.arc(ex, ey, 26, 0, Math.PI * 2);
      ctx.moveTo(ex - 40, ey);
      ctx.lineTo(ex + 40, ey);
      ctx.moveTo(ex, ey - 40);
      ctx.lineTo(ex, ey + 40);
      ctx.stroke();

      if (trusted || tentative) {
        ctx.strokeStyle = trusted ? (ok ? '#34d399' : '#f87171') : '#fcd34d';
        ctx.fillStyle = ctx.strokeStyle;
        ctx.lineWidth = 4;
        if (!trusted && ctx.setLineDash) ctx.setLineDash([10, 8]);
        ctx.beginPath();
        ctx.arc(cx, cy, 18, 0, Math.PI * 2);
        ctx.stroke();
        if (!trusted && ctx.setLineDash) ctx.setLineDash([]);
        if (cx !== ex || cy !== ey) {
          var ang = Math.atan2(cy - ey, cx - ex);
          ctx.beginPath();
          ctx.moveTo(ex, ey);
          ctx.lineTo(cx, cy);
          ctx.stroke();
          ctx.beginPath();
          ctx.moveTo(cx, cy);
          ctx.lineTo(cx - 22 * Math.cos(ang - 0.4), cy - 22 * Math.sin(ang - 0.4));
          ctx.lineTo(cx - 22 * Math.cos(ang + 0.4), cy - 22 * Math.sin(ang + 0.4));
          ctx.closePath();
          ctx.fill();
        }
      }

      var text = name + (trusted
        ? ' ' + fmtSigned(m.dx) + ',' + fmtSigned(m.dy) + ' (' + (m.drift_px || 0).toFixed(1) + ' px)'
        : tentative
          ? ' ~' + fmtSigned(m.dx) + ',' + fmtSigned(m.dy) + ' tentative'
          : ' untrusted');
      ctx.font = '600 30px ui-monospace, SFMono-Regular, Menlo, monospace';
      var tw = ctx.measureText(text).width;
      var lx = Math.min(Math.max(ex - tw / 2, 8), w - tw - 16);
      ctx.fillStyle = 'rgba(11,18,32,.78)';
      ctx.fillRect(lx - 8, ey - 86, tw + 16, 42);
      ctx.fillStyle = trusted ? (ok ? '#34d399' : '#f87171') : tentative ? '#fcd34d' : '#94a3b8';
      ctx.fillText(text, lx, ey - 54);
    });
  }

  function draw() {
    var w = canvas.width, h = canvas.height;
    var mode = viewMode ? viewMode.value : 'wire';
    ctx.clearRect(0, 0, w, h);
    if (mode === 'blend') {
      if (baseReady) {
        ctx.globalAlpha = 1;
        ctx.drawImage(baseImg, 0, 0, w, h);
      }
      if (liveReady) {
        ctx.globalAlpha = baseReady ? Number(blend.value) / 100 : 1;
        ctx.drawImage(liveImg, 0, 0, w, h);
        ctx.globalAlpha = 1;
      }
    } else if (mode === 'live') {
      if (liveReady) {
        ctx.globalAlpha = 1;
        ctx.drawImage(liveImg, 0, 0, w, h);
      } else if (baseReady) {
        ctx.globalAlpha = 1;
        ctx.drawImage(baseImg, 0, 0, w, h);
      }
    } else {
      // Wireframe: contrast-lifted dimmed live image with the baseline's edge
      // lines on top (so night frames stay legible).
      ctx.fillStyle = '#000';
      ctx.fillRect(0, 0, w, h);
      if (liveReady) {
        ctx.globalAlpha = 0.72;
        ctx.drawImage(liveLift || liveImg, 0, 0, w, h);
        ctx.globalAlpha = 1;
      } else if (baseReady) {
        ctx.globalAlpha = 0.4;
        ctx.drawImage(baseImg, 0, 0, w, h);
        ctx.globalAlpha = 1;
      }
      if (baseReady && edgeCanvas) {
        ctx.globalAlpha = 1;
        ctx.drawImage(edgeCanvas, 0, 0, w, h);
        ctx.globalAlpha = 1;
      }
    }
    if (marks.checked && state && state.landmarks) drawMarks();
    if (!baseReady && !liveReady) {
      emptyEl.hidden = false;
      emptyEl.textContent = (state && state.baseline_available === false)
        ? 'No baseline yet - the guard seeds one from the next good frame.'
        : 'Waiting for camera frames...';
    } else {
      emptyEl.hidden = true;
    }
  }

  function moveAdvice(dx, dy) {
    var scene = [], moves = [];
    if (Math.abs(dx) >= 1) {
      scene.push(fmtSigned(dx) + ' px horizontally');
      moves.push('pan camera ' + (dx > 0 ? 'right (moves the scene left)' : 'left (moves the scene right)'));
    }
    if (Math.abs(dy) >= 1) {
      scene.push(fmtSigned(dy) + ' px vertically');
      moves.push('tilt camera ' + (dy > 0 ? 'down (moves the scene up)' : 'up (moves the scene down)'));
    }
    if (!scene.length) return 'Scene looks centred within a pixel - try a tiny nudge and re-check.';
    return 'Scene is shifted ' + scene.join(', ') + ' vs baseline -> ' + moves.join(' and ') + '.';
  }

  function nudgeHint() {
    if (!state) return '';
    var lms = state.landmarks || {};
    var worst = null;
    var bestTentative = null;
    var bestTentativeName = null;
    Object.keys(lms).forEach(function (k) {
      var m = lms[k];
      if (isTrusted(m)) {
        if (!worst || (m.drift_px || 0) > (worst.drift_px || 0)) worst = m;
      } else if (isTentative(m)) {
        if (!bestTentative || (m.score || 0) > (bestTentative.score || 0)) {
          bestTentative = m;
          bestTentativeName = k;
        }
      }
    });
    if (!worst) {
      if (bestTentative) {
        return 'Low-confidence match only (dark/occluded) - ' + bestTentativeName + ' suggests: ' +
          moveAdvice(bestTentative.dx || 0, bestTentative.dy || 0) +
          ' Tentative, so confirm against the amber wireframe.';
      }
      return 'Landmark match is untrusted right now (dark or occluded) - use the wireframe overlay to line the scene up.';
    }
    var drift = worst.drift_px || 0;
    var tol = state.tolerance_px || 8;
    if (drift <= tol) {
      if (drift <= 2) {
        return "In tolerance (<= 2 px): the next normal guard check can refresh this hour's baseline.";
      }
      return 'In tolerance. Fine-tune below 2 px if you can so the next hourly check refreshes the baseline.';
    }
    return moveAdvice(worst.dx || 0, worst.dy || 0);
  }

  function renderStatus(s) {
    state = s;
    pill.textContent = s.state || 'unknown';
    pill.className = 'pill ' + (s.state === 'ok' ? 'ok' : s.state === 'moved' ? 'bad' : s.state === 'unmatched' ? 'warn' : '');
    driftEl.textContent = s.drift_px == null ? '-' : Number(s.drift_px).toFixed(1) + ' px';
    driftEl.className = 'reo-drift ' + (s.state === 'ok' ? 'ok' : s.state === 'moved' ? 'bad' : '');
    var meta = [];
    if (s.checked_at) {
      try { meta.push('checked ' + new Date(s.checked_at).toLocaleTimeString()); } catch (e) {}
    }
    if (s.baseline_hour != null) {
      meta.push('baseline ' + String(s.baseline_hour).padStart(2, '0') + ':00');
    }
    if (s.tolerance_px != null) meta.push('tolerance ' + Number(s.tolerance_px) + ' px');
    if (s.landmark) meta.push('worst at ' + s.landmark);
    metaEl.textContent = meta.join(' | ');
    hintEl.textContent = nudgeHint();
    if (!s.guard_enabled) {
      modeEl.textContent = 'Guard is disabled, so live matching is unavailable.';
    } else if (s.active) {
      modeEl.textContent = 'Reorient mode active - live checks about every 1.5 s, auto-expires in ' +
        Math.max(1, Math.ceil((s.remaining_s || 0) / 60)) + ' min.';
    } else {
      modeEl.textContent = 'Reorient mode inactive.';
    }
  }

  function refreshStatus() {
    fetch(statusUrl, {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (s) {
      renderStatus(s);
      if (s.width && (canvas.width !== s.width || canvas.height !== s.height)) {
        canvas.width = s.width;
        canvas.height = s.height;
      }
      if (s.baseline_available && (loadedBaseHour !== s.baseline_hour || !baseReady)) {
        loadedBaseHour = s.baseline_hour;
        baseReady = false;
        edgeCanvas = null;
        var b = new Image();
        b.onload = function () {
          baseImg = b;
          baseReady = true;
          try {
            edgeCanvas = buildEdges(b);
          } catch (e) {
            edgeCanvas = null;
          }
          draw();
        };
        b.src = baselineUrl + '?h=' + encodeURIComponent(s.baseline_hour) +
          (baseBust ? '&t=' + baseBust : '');
      }
      if (s.current_available) {
        var im = new Image();
        im.onload = function () {
          liveImg = im;
          if (liveLiftSrc !== im) {
            try {
              liveLift = liftCanvas(im);
            } catch (e) {
              liveLift = null;
            }
            liveLiftSrc = im;
          }
          liveReady = true;
          draw();
        };
        im.src = currentUrl + '?t=' + Date.now();
      }
      draw();
    }).catch(function () {});
  }

  function stopMode() {
    if (stopping) return;
    stopping = true;
    if (pollTimer) clearInterval(pollTimer);
    try {
      navigator.sendBeacon('/reorient/stop');
    } catch (e) {
      fetch('/reorient/stop', {method: 'POST', keepalive: true}).catch(function () {});
    }
  }

  function finish() {
    if (pollTimer) clearInterval(pollTimer);
    stopping = true;
    fetch('/reorient/stop', {method: 'POST'})
      .catch(function () {})
      .then(function () { window.location.href = '/status'; });
  }

  blend.addEventListener('input', function () {
    blendVal.textContent = blend.value + '% live';
    draw();
  });
  marks.addEventListener('change', draw);
  if (viewMode) {
    viewMode.addEventListener('change', function () {
      if (blendBox) blendBox.hidden = viewMode.value !== 'blend';
      draw();
    });
  }
  // Fullscreen alignment view: a CSS fixed overlay that fills the viewport
  // (works on phone browsers, including iOS where the Fullscreen API is
  // limited), upgraded to native fullscreen where supported. The live canvas
  // and its controls are moved into the overlay and put back on exit, so all
  // existing handlers and the redraw loop keep working untouched.
  function enterFs() {
    if (!fsEl.hidden) return;
    canvasAnchor = document.createElement('span');
    canvas.parentNode.insertBefore(canvasAnchor, canvas);
    controlsAnchor = document.createElement('span');
    controls.parentNode.insertBefore(controlsAnchor, controls);
    fsStage.appendChild(canvas);
    fsBar.insertBefore(controls, fsExit);
    fsEl.hidden = false;
    document.body.classList.add('fs-open');
    draw();
    if (fsEl.requestFullscreen) {
      try {
        var p = fsEl.requestFullscreen();
        if (p && p.catch) p.catch(function () {});
      } catch (e) {}
    }
  }

  function exitFs() {
    if (fsEl.hidden) return;
    fsEl.hidden = true;
    document.body.classList.remove('fs-open');
    if (canvasAnchor && canvasAnchor.parentNode) {
      canvasAnchor.parentNode.insertBefore(canvas, canvasAnchor);
      canvasAnchor.parentNode.removeChild(canvasAnchor);
    } else if (canvasWrap) {
      canvasWrap.insertBefore(canvas, emptyEl);
    }
    canvasAnchor = null;
    if (controlsAnchor && controlsAnchor.parentNode) {
      controlsAnchor.parentNode.insertBefore(controls, controlsAnchor);
      controlsAnchor.parentNode.removeChild(controlsAnchor);
    } else if (stageCard) {
      stageCard.appendChild(controls);
    }
    controlsAnchor = null;
    if (document.fullscreenElement) {
      try {
        var p = document.exitFullscreen();
        if (p && p.catch) p.catch(function () {});
      } catch (e) {}
    }
    draw();
  }

  fsToggle.addEventListener('click', enterFs);
  fsExit.addEventListener('click', exitFs);
  document.addEventListener('fullscreenchange', function () {
    // User left native fullscreen (Esc/gesture): drop the overlay too.
    if (!document.fullscreenElement && !fsEl.hidden) exitFs();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !fsEl.hidden) exitFs();
  });
  finishBtn.addEventListener('click', finish);
  adoptBtn.addEventListener('click', function () {
    adoptConfirm.hidden = false;
    adoptBtn.hidden = true;
    adoptMsg.textContent = '';
  });
  adoptNo.addEventListener('click', function () {
    adoptConfirm.hidden = true;
    adoptBtn.hidden = false;
  });
  adoptYes.addEventListener('click', function () {
    if (adoptYes.disabled) return;
    adoptYes.disabled = true;
    fetch('/reorient/adopt', {method: 'POST'})
      .then(function (r) { return r.json(); })
      .then(function (s) {
        adoptYes.disabled = false;
        adoptConfirm.hidden = true;
        adoptBtn.hidden = false;
        if (s.adopted) {
          var n = (s.hours || []).length;
          adoptMsg.textContent = 'Adopted the current view as the guard baseline (' + n +
            ' hour baseline' + (n === 1 ? '' : 's') + ').';
          // Baseline files were replaced in place: force the overlay to refetch.
          baseBust = Date.now();
          loadedBaseHour = null;
          baseReady = false;
          renderStatus(s);
          refreshStatus();
        } else {
          adoptMsg.textContent = 'Could not adopt baseline: ' + (s.reason || 'unknown error') + '.';
        }
      })
      .catch(function () {
        adoptYes.disabled = false;
        adoptMsg.textContent = 'Could not adopt baseline (request failed).';
      });
  });
  window.addEventListener('pagehide', stopMode);

  fetch('/reorient/start', {method: 'POST'})
    .then(function (r) { return r.json(); })
    .then(function (s) {
      renderStatus(s);
      refreshStatus();
      pollTimer = setInterval(refreshStatus, 1000);
    })
    .catch(function () {
      hintEl.textContent = 'Could not start reorient mode.';
    });
})();
"""


def render_reorient_page(snap: dict) -> str:
    """Live camera-reorientation page: baseline/live overlay + drift feedback."""
    g_state = snap.get("state") or "unknown"
    pill_cls = {"ok": "ok", "moved": "bad", "unmatched": "warn"}.get(g_state, "")
    drift = snap.get("drift_px")
    drift_text = "-" if drift is None else f"{drift:.1f} px"
    drift_cls = {"ok": "ok", "moved": "bad"}.get(g_state, "")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>traffic-capture - reorient camera</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="theme-color" content="#0b1220">
<style>{STATUS_PAGE_CSS}{REORIENT_PAGE_CSS}</style>
</head>
<body>
<header class="topbar">
<div class="wrap bar">
<span class="wordmark">traffic-capture <span class="muted">- reorient camera</span></span>
<button class="btn primary" type="button" id="finish">Done</button>
</div>
</header>
<main class="wrap">
<div class="card reo-head">
<div class="reo-readout">
<span class="pill {pill_cls}" id="state-pill">{_esc(g_state)}</span>
<span class="reo-drift {drift_cls}" id="drift">{_esc(drift_text)}</span>
<span class="hint" id="meta"></span>
</div>
<p class="reo-hint" id="hint">Starting reorient mode...</p>
</div>
<div class="card still reo-stage">
<div class="reo-canvas-wrap">
<canvas id="view" width="1920" height="1080" aria-label="Baseline and live camera overlay"></canvas>
<div class="reo-empty" id="empty" hidden>Waiting for camera frames...</div>
</div>
<div class="reo-controls" id="reo-controls">
<label class="reo-toggle" for="view-mode">View</label>
<select id="view-mode" class="reo-select" aria-label="Overlay view mode">
<option value="wire" selected>Wireframe</option>
<option value="blend">Blend (ghost)</option>
<option value="live">Live only</option>
</select>
<span class="reo-blend-box" id="blend-box" hidden>
<span class="reo-blend">Baseline</span>
<input id="blend" type="range" min="0" max="100" value="50" aria-label="Baseline to live blend">
<span class="reo-blend">Live</span>
<span class="hint" id="blend-val">50% live</span>
</span>
<label class="reo-toggle"><input id="marks" type="checkbox" checked> landmarks</label>
<button class="btn" type="button" id="fs-toggle">Fullscreen</button>
</div>
</div>
<div class="reo-fs" id="reo-fs" hidden>
<div class="reo-fs-stage" id="reo-fs-stage"></div>
<div class="reo-fs-bar" id="reo-fs-bar">
<button class="btn primary" type="button" id="reo-fs-exit">Exit fullscreen</button>
</div>
</div>
<div class="card reo-adopt">
<p>Once the camera is where you want it (even if the guard can't certify a match at night), you can make the current view the new baseline for every hour.</p>
<button class="btn" type="button" id="adopt">Adopt current framing</button>
<span class="reo-adopt-confirm" id="adopt-confirm" hidden>
<span>Replace all saved baselines with the current view?</span>
<button class="btn reo-cta" type="button" id="adopt-yes">Replace baselines</button>
<button class="btn" type="button" id="adopt-no">Cancel</button>
</span>
<p class="reo-adopt-result" id="adopt-result" role="status"></p>
</div>
<p class="hint">Nudge the mount until the live frame lines up with the baseline and drift drops below tolerance. Wireframe shows the baseline's edges in amber over the live frame (brightened and thresholded so it stays readable at night); cyan marks the baseline landmark position, green/red marks a trusted match, and a dashed amber ring with a <code>~</code> offset is a low-confidence tentative match to steer by after dark. Use <strong>Fullscreen</strong> (under the overlay) to fill the screen while nudging the mount; the View selector and landmarks toggle stay available there. Reorient mode stops when you press Done, leave the page, or after 15 minutes.</p>
<p class="hint" id="mode-status"></p>
<footer class="micro" style="margin-top:12px"><span id="build-info">{_esc(_build_footer(snap))}</span></footer>
</main>
<script>{REORIENT_PAGE_SCRIPT}</script>
</body>
</html>
"""


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _static_bytes(name: str) -> bytes | None:
    path = STATIC_DIR / name
    try:
        return path.read_bytes()
    except OSError:
        return None


MANIFEST = json.dumps(
    {
        "name": "traffic-capture",
        "short_name": "traffic",
        "description": "Highway traffic recorder status page.",
        "start_url": "/status",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b1220",
        "theme_color": "#0b1220",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    },
    indent=2,
)


@lru_cache(maxsize=8)
def _zone(name: str):
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:  # noqa: BLE001 - missing tzdata falls back to UTC
        return UTC


def _fmt_local_dt(dt: datetime, tz_name: str, now_local: datetime) -> str:
    loc = dt.astimezone(_zone(tz_name))
    if loc.date() == now_local.date():
        return loc.strftime("%H:%M:%S %Z")
    return loc.strftime("%Y-%m-%d %H:%M %Z")


def _fmt_local_iso(value: str | None, tz_name: str, now_local: datetime) -> str:
    if not value:
        return "n/a"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    return _fmt_local_dt(dt, tz_name, now_local)


def _fmt_local_mtime(path: str, tz_name: str, now_local: datetime) -> str:
    try:
        return _fmt_local_dt(
            datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC),
            tz_name,
            now_local,
        )
    except OSError:
        return "n/a"


def iso_mtime(path: str) -> str:
    try:
        dt = datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return "n/a"


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    m, sec = divmod(max(0, total), 60)
    return f"{m}:{sec:02d}"


def _fmt_interval(seconds: float) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        h = int(seconds // 3600)
        return f"{h} h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)} min"
    return f"{seconds:g} s"


def _build_footer(snap: dict) -> str:
    """Short build id + local build time so a stale image is obvious."""
    bid = str(snap.get("build_id") or "dev")
    short = bid[:12] if len(bid) > 12 else bid
    parts = [f"build {short}"]
    raw = snap.get("build_time") or ""
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            tz_name = str(snap.get("display_tz") or "America/New_York")
            local = dt.astimezone(_zone(tz_name))
            parts.append("built " + local.strftime("%Y-%m-%d %H:%M %Z"))
        except ValueError:
            parts.append("built " + str(raw))
    return " · ".join(parts)


def _disk_cell(snap: dict, extrap_gb_day: float) -> str:
    """Dataset footprint, free space, and projected 90-day steady-state size."""
    free = snap.get("disk_free_gb")
    if free is None:
        return _esc("unknown")
    ret = snap.get("retention") or {}
    parts = []
    ds_bytes = ret.get("dataset_bytes")
    if ds_bytes is None:
        ds_bytes = ret.get("bytes")
    if ds_bytes is not None:
        parts.append(f"{_fmt_bytes(int(ds_bytes))} used by this dataset")
    parts.append(f"{free:.1f} GB free")
    target = int(snap.get("retention_days") or 0)
    if target > 0 and extrap_gb_day > 0:
        steady_gb = extrap_gb_day * target
        est = f"~{extrap_gb_day:.1f} GB/day → ~{steady_gb:.0f} GB at {target}-day steady state"
        if steady_gb <= free:
            est += " (fits)"
        else:
            est += f" (exceeds free by ~{steady_gb - free:.0f} GB)"
        parts.append(est)
    return _esc(" — ".join(parts))


def _retention_payload(snap: dict) -> dict:
    """Flat JSON view of retention progress for dashboard widgets (gethomepage)."""
    target = int(snap.get("retention_days") or 0)
    ret = snap.get("retention") or {}
    have = int(ret.get("day_count") or 0)
    pct = 0.0
    if target > 0:
        pct = round(max(0.0, min(100.0, have / target * 100.0)), 1)
    free_gb = snap.get("disk_free_gb")
    return {
        "days": f"{have} / {target}" if target > 0 else "off",
        "day_count": have,
        "target_days": target,
        "percent": pct,
        "segments": int(ret.get("segments") or 0),
        "dataset_bytes": int(ret.get("dataset_bytes") or ret.get("bytes") or 0),
        "free_bytes": None if free_gb is None else int(free_gb * 1024**3),
        "oldest_day": ret.get("oldest_day"),
        "target_reached": bool(ret.get("alerted")) or (target > 0 and have >= target),
        "scanned_at": ret.get("scanned_at"),
    }


def _retention_hero(snap: dict) -> str:
    """Prominent top card: retained-days progress towards the retention target."""
    target = int(snap.get("retention_days") or 0)
    ret = snap.get("retention") or {}
    if target <= 0:
        return (
            '<section class="card hero"><div class="hero-line">'
            "retention disabled</div></section>"
        )
    have = int(ret.get("day_count") or 0)
    pct = max(0.0, min(100.0, have / target * 100.0))
    reached = bool(ret.get("alerted")) or have >= target
    cls = "ok" if reached else ""
    bar = f'<span class="pbar {cls}"><i style="width:{pct:.1f}%"></i></span>'
    text = f"{have} of {target} days ({pct:.0f}%)"
    if ret.get("segments") is not None:
        text += f" — {ret['segments']} segments"
    if reached:
        text += " — target reached"
    oldest = ret.get("oldest_day")
    if oldest:
        try:
            oldest_fmt = datetime.strptime(oldest, "%Y-%m-%d").strftime("%a %d %b %Y")
        except ValueError:
            oldest_fmt = oldest
        text += f" — oldest {oldest_fmt}"
    return (
        '<section class="card hero">'
        '<div class="hero-head">'
        '<span class="micro">Retention progress</span>'
        f'<span class="hero-pct {cls}">{pct:.0f}%</span>'
        "</div>"
        f"{bar}"
        f'<div class="hero-line">{_esc(text)}</div>'
        "</section>"
    )


def _guard_cta(guard_state: str) -> str:
    """Warning-button entry into reorient mode for non-ok guard states."""
    label = {
        "moved": "Camera Moved",
        "unmatched": "Camera Unverified",
    }.get(guard_state)
    if label is None:
        return ""
    return (
        f'<a class="btn reo-cta" href="/reorient" role="button">{_esc(label)}</a>'
    )


def render_status_page(snap: dict) -> str:
    now = snap["now"]
    tz_name = snap.get("display_tz") or "America/New_York"
    mid = datetime.fromtimestamp(now, tz=UTC)
    now_local = mid.astimezone(_zone(tz_name))
    elapsed_today = mid.hour * 3600 + mid.minute * 60 + mid.second
    elapsed_today = max(1, elapsed_today)
    bytes_today = snap["bytes_today"]
    hist_gb_day = (snap.get("retention") or {}).get("gb_per_day")
    if hist_gb_day and hist_gb_day > 0:
        extrap_gb_day = float(hist_gb_day)
        rate_text = f"~{extrap_gb_day:.2f} GB/day average over retained data"
    else:
        extrap_gb_day = (bytes_today / elapsed_today) * 86400 / 1e9
        rate_text = f"~{extrap_gb_day:.2f} GB/day extrapolated"

    recording = bool(snap["recording"])
    rec_text = "recording" if recording else "not recording"
    if snap.get("stopped_reason"):
        rec_text += f" — {snap['stopped_reason']}"
    pill_cls = "ok" if recording else "bad"

    disk_text = _disk_cell(snap, extrap_gb_day)

    last_gap = snap.get("last_gap")
    if last_gap:
        gap_to = (
            _fmt_local_iso(last_gap.get("to"), tz_name, now_local)
            if last_gap.get("to")
            else "open"
        )
        gap_text = (
            f"{_fmt_local_iso(last_gap.get('from'), tz_name, now_local)} → {gap_to} "
            f"({last_gap.get('reason')})"
        )
    else:
        gap_text = "none"

    guard_taken = ""
    if snap.get("latest_frame_path"):
        guard_mtime = _fmt_local_mtime(snap["latest_frame_path"], tz_name, now_local)
        checked = (snap.get("guard") or {}).get("checked_at")
        guard_taken = _fmt_local_iso(checked, tz_name, now_local) if checked else guard_mtime

    stream_taken = ""
    if snap.get("latest_stream_path"):
        stream_taken = _fmt_local_mtime(
            snap["latest_stream_path"], tz_name, now_local
        )

    guard = snap.get("guard") or {}
    g_state = guard.get("state") or "unknown"
    g_cls = {"ok": "ok", "moved": "bad", "unmatched": "warn"}.get(g_state, "")
    g_drift = guard.get("drift_px")
    g_parts = [g_state]
    if g_drift is not None:
        g_parts.append(f"drift {g_drift:.1f} px at {guard.get('landmark') or 'n/a'}")
    if guard.get("checked_at"):
        g_parts.append(
            f"checked {_fmt_local_iso(guard['checked_at'], tz_name, now_local)}"
        )
    if guard.get("baseline_hour") is not None:
        base = f"baseline {guard['baseline_hour']:02d}:00"
        if guard.get("baseline_at"):
            base += f" ({_fmt_local_iso(guard['baseline_at'], tz_name, now_local)})"
        if guard.get("baselines"):
            base += f" of {guard['baselines']}"
        g_parts.append(base)
    g_parts.append(f"tolerance {guard.get('tolerance_px', snap.get('guard_tolerance_px', 8)):g} px")
    g_text = " · ".join(g_parts)

    rows = [
        ("Recording", f'<span class="pill {pill_cls}">{_esc(rec_text)}</span>'),
        (
            "Bytes written today",
            _esc(f"{_fmt_bytes(bytes_today)} — {rate_text}"),
        ),
        ("Disk space", _esc(disk_text)),
        ("Gaps today", _esc(snap["gaps_today"])),
    ]
    if last_gap:
        rows.append(("Last gap", _esc(gap_text)))
    rows += [
        (
            "Camera position guard",
            f'<span class="pill {g_cls}">{_esc(g_state)}</span> '
            f'<span class="hint">{_esc(g_text)}</span> '
            '<span class="guard-check-row">'
            '<button class="btn guard-check" type="button" id="verify-now">Verify now</button>'
            "</span>",
        ),
        (
            "Config",
            _esc(
                f"{snap['fps']} fps, CRF {snap['crf']}, "
                f"segment {_fmt_interval(float(snap['segment_seconds']))}, "
                f"guard every {_fmt_interval(guard.get('interval_seconds', 3600.0))}"
            ),
        ),
    ]
    rows_html = "\n".join(
        f'<tr><th>{_esc(k)}</th><td class="val">{v}</td></tr>' for k, v in rows
    )
    guard_img = (
        '<button class="zoom" type="button" data-shot="guard" '
        'aria-label="Expand guard frame to full screen">'
        f'<img src="/latest.jpg?t={int(now)}" alt="latest guard frame">'
        "</button>"
        if snap.get("latest_frame_path")
        else '<p class="empty">No guard frame captured yet.</p>'
    )
    guard_cta = _guard_cta(g_state)
    stream_img = (
        '<button class="zoom" type="button" data-shot="stream" '
        'aria-label="Expand traffic stream frame to full screen">'
        f'<img src="/latest-stream.jpg?t={int(now)}" alt="latest traffic stream frame">'
        "</button>"
        if snap.get("latest_stream_path")
        else '<p class="empty">No stream frame captured yet.</p>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>traffic-capture status</title>
<meta http-equiv="refresh" content="10">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/favicon.png" sizes="32x32" type="image/png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest">
<meta name="theme-color" content="#0b1220">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="traffic-capture">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<style>{STATUS_PAGE_CSS}{REORIENT_PAGE_CSS}</style>
</head>
<body>
<header class="topbar">
<div class="wrap bar">
<span class="wordmark">traffic-capture</span>
<span class="pill {pill_cls}">{_esc(rec_text)}</span>
</div>
</header>
<main class="wrap">
{_retention_hero(snap)}
{guard_cta}
<p class="lede" style="margin-top:16px">Highway traffic recorder</p>
<h2 class="section-title">Latest traffic stream <span class="quiet" style="text-transform:none;letter-spacing:0">— taken {_esc(stream_taken or "n/a")}</span></h2>
<div class="card still">
{stream_img}
</div>
<h2 class="section-title">Latest guard frame <span class="quiet" style="text-transform:none;letter-spacing:0">— taken {_esc(guard_taken or "n/a")}</span></h2>
<div class="card still">
{guard_img}
</div>
<h2 class="section-title">Recorder</h2>
<div class="card">
<table class="stats">
{rows_html}
</table>
</div>
<footer class="micro" style="margin-top:12px">Refreshes every 10 s · tap an image to expand<br><span id="build-info">{_esc(_build_footer(snap))}</span></footer>
</main>
<div class="fs" id="fs" hidden>
<img id="fs-img" alt="">
<button class="close" type="button" aria-label="Close full screen">\u2715</button>
</div>
<script>
(function () {{
  var KEY = 'trafficCaptureFullscreen';
  var fs = document.getElementById('fs');
  var fimg = document.getElementById('fs-img');
  function open(key) {{
    var img = document.querySelector('.zoom[data-shot="' + key + '"] img');
    if (!img) return;
    fimg.src = img.currentSrc || img.src;
    fimg.alt = img.alt;
    fs.hidden = false;
    document.body.classList.add('fs-open');
  }}
  function close() {{
    fs.hidden = true;
    fimg.removeAttribute('src');
    document.body.classList.remove('fs-open');
    try {{ sessionStorage.removeItem(KEY); }} catch (e) {{}}
  }}
  document.querySelectorAll('.zoom').forEach(function (btn) {{
    btn.addEventListener('click', function () {{
      var key = btn.getAttribute('data-shot');
      open(key);
      try {{ sessionStorage.setItem(KEY, key); }} catch (e) {{}}
    }});
  }});
  fs.addEventListener('click', close);
  document.addEventListener('keydown', function (e) {{
    if (e.key === 'Escape' && !fs.hidden) close();
  }});
  try {{
    var saved = sessionStorage.getItem(KEY);
    if (saved) open(saved);
  }} catch (e) {{}}
  var verifyBtn = document.getElementById('verify-now');
  if (verifyBtn) {{
    verifyBtn.addEventListener('click', function () {{
      verifyBtn.disabled = true;
      verifyBtn.textContent = 'Checking...';
      fetch('/guard/check', {{method: 'POST'}})
        .then(function (r) {{ return r.json(); }})
        .then(function () {{ window.location.reload(); }})
        .catch(function () {{
          verifyBtn.disabled = false;
          verifyBtn.textContent = 'Verify now';
        }});
    }});
  }}
}})();
</script>
</body>
</html>
"""


STATIC_ROUTES = {
    "/favicon.svg": "image/svg+xml",
    "/favicon.png": "image/png",
    "/favicon-64.png": "image/png",
    "/apple-touch-icon.png": "image/png",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
    "/icon-maskable-512.png": "image/png",
}


class _Handler(BaseHTTPRequestHandler):
    server_version = "traffic-capture/0.1"
    recorder: Recorder  # set on the subclass created in make_server

    _head = False

    def _send(self, status: int, content_type: str, body: bytes, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if not self._head:
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        self._head = True
        self.do_GET()

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _health_payload(self) -> tuple[int, dict]:
        rec = self.recorder
        snap = rec.snapshot()
        now = snap["now"]
        # grace is measured from process start
        uptime = now - rec.start_wall
        age = snap["last_frame_age_s"]
        recording = bool(snap["recording"])
        recently_recorded = recording and age is not None and age <= 30.0
        in_grace = uptime <= rec.config.health_unrecorded_grace_seconds
        ok = recently_recorded or in_grace
        payload = {
            "status": "ok" if ok else "error",
            "ok": ok,
            "recording": recording,
            "last_frame_age_s": age,
            "disk_free_gb": (
                None if snap["disk_free_gb"] is None else round(snap["disk_free_gb"], 1)
            ),
            "stopped_reason": snap["stopped_reason"],
            "segments_today": snap["segments_today"],
            "gaps_today": snap["gaps_today"],
            "guard": {
                "state": (snap.get("guard") or {}).get("state", "unknown"),
                "drift_px": (snap.get("guard") or {}).get("drift_px"),
                "checked_at": (snap.get("guard") or {}).get("checked_at"),
            },
        }
        return (200 if ok else 503), payload

    def do_GET(self) -> None:  # noqa: N802
        path = self._path()
        rec = self.recorder
        if path == "/healthz":
            status, payload = self._health_payload()
            self._send(
                status, "application/json", json.dumps(payload).encode("utf-8")
            )
            return
        if path == "/retention.json":
            snap = rec.snapshot()
            body = json.dumps(_retention_payload(snap)).encode("utf-8")
            self._send(200, "application/json", body)
            return
        if path in ("/", "/status"):
            if path == "/":
                self.send_response(302)
                self.send_header("Location", "/status")
                self.end_headers()
                return
            snap = rec.snapshot()
            body = render_status_page(snap).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/latest.jpg":
            self._serve_latest("latest_frame_path")
            return
        if path == "/latest-stream.jpg":
            self._serve_latest("latest_stream_path")
            return
        if path == "/reorient":
            body = render_reorient_page(rec.reorient_snapshot()).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/reorient/status.json":
            payload = json.dumps(rec.reorient_snapshot()).encode("utf-8")
            self._send(200, "application/json", payload)
            return
        if path == "/reorient/current.jpg":
            self._serve_path(rec.guard_reorient_latest_path)
            return
        if path == "/reorient/baseline.jpg":
            base_path, _ = rec.reorient_baseline()
            self._serve_path(base_path)
            return
        if path == "/manifest.webmanifest":
            self._send(
                200,
                "application/manifest+json",
                MANIFEST.encode("utf-8"),
                {"Cache-Control": "public, max-age=3600"},
            )
            return
        if path in STATIC_ROUTES:
            data = _static_bytes(path.lstrip("/"))
            if data is not None:
                self._send(
                    200,
                    STATIC_ROUTES[path],
                    data,
                    {"Cache-Control": "public, max-age=86400"},
                )
                return
        self._send(404, "text/plain", b"not found\n")

    def _serve_latest(self, key: str) -> None:
        rec = self.recorder
        snap = rec.snapshot()
        image_path = snap.get(key)
        self._serve_path(Path(image_path) if image_path else None)

    def _serve_path(self, image_path: Path | None) -> None:
        rec = self.recorder
        if image_path is None:
            self._send(404, "text/plain", b"no frame yet\n")
            return
        try:
            resolved = Path(image_path).resolve()
            root = Path(rec.config.output_dir).resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            self._send(404, "text/plain", b"no frame yet\n")
            return
        try:
            data = resolved.read_bytes()
        except OSError:
            self._send(404, "text/plain", b"no frame yet\n")
            return
        self._send(200, "image/jpeg", data)

    def do_POST(self) -> None:  # noqa: N802
        path = self._path()
        rec = self.recorder
        if path == "/reorient/start":
            payload = rec.start_reorient()
        elif path == "/reorient/stop":
            payload = rec.stop_reorient()
        elif path == "/reorient/adopt":
            payload = rec.adopt_reorient_baseline()
        elif path == "/guard/check":
            before = rec.snapshot()["guard"].get("checked_at")
            requested = rec.request_guard_check()
            snap = rec.snapshot()
            if requested:
                deadline = time.time() + 6.0
                changed_at = None
                while time.time() < deadline:
                    snap = rec.snapshot()
                    guard = snap["guard"]
                    if guard.get("checked_at") != before:
                        changed_at = changed_at or time.time()
                        if guard.get("state") != "unmatched":
                            break
                        # An unmatched verdict may be a lighting-mismatch
                        # baseline refresh followed by an immediate recheck;
                        # give that a moment to settle before reporting.
                        if time.time() - changed_at >= 1.5:
                            break
                    time.sleep(0.05)
            payload = {"requested": requested, "guard": snap["guard"]}
        else:
            self._send(404, "text/plain", b"not found\n")
            return
        self._send(200, "application/json", json.dumps(payload).encode("utf-8"))

    def log_message(self, fmt: str, *args) -> None:
        """Quiet the default one-line-per-request stderr logging."""


def make_server(host: str, port: int, recorder: Recorder) -> ThreadingHTTPServer:
    handler = type("_RecorderHandler", (_Handler,), {"recorder": recorder})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
