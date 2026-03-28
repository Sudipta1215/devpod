"""
pages/Generated_Project.py — Streamlit page for live Flask app preview.

FIXES vs previous version:
  1. Imports launch_flask_app + get_flask_proc + FLASK_PORT from master_agent
     — single source of truth, no hardcoded port numbers here.
  2. launch_flask_app() handles pip install, port clearing, and process
     management — this page just calls it and reads the result.
  3. Shows flask_error.log when server fails to start so you can debug.
  4. "Open in New Tab" button uses the correct FLASK_PORT constant.
  5. Server health-check via socket before showing "running" badge.
  6. Stop Server button terminates the process and clears the port.
  7. Source code expanders read directly from generated_project/ on disk.
  8. Run Tests button runs pytest in a subprocess and streams output.
"""

import sys
import os
import socket
import subprocess
import time
from pathlib import Path

# ── Ensure project root is on sys.path ────────────────────────────────────────
_PAGE_DIR    = Path(__file__).parent.absolute()           # DevVerse/pages/
_PROJECT_ROOT = _PAGE_DIR.parent.absolute()               # DevVerse/
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import streamlit as st

# ── Import launcher from master_agent — single source of truth ───────────────
from agents.master_agent import (
    launch_flask_app,
    get_flask_proc,
    FLASK_PORT,
    _ensure_complete_app,
    _PROJECT_ROOT as MA_ROOT,
)

# ── Constants ─────────────────────────────────────────────────────────────────
GEN_DIR      = MA_ROOT / "generated_project"
FLASK_URL    = f"http://localhost:{FLASK_PORT}"
LOG_PATH     = GEN_DIR / "flask_error.log"

FILE_MAP = {
    "app.py":                   "python",
    "requirements.txt":         "text",
    "static/style.css":         "css",
    "templates/index.html":     "html",
    "templates/vibration.html": "html",
    "templates/power.html":     "html",
    "templates/priority.html":  "html",
    "test_app.py":              "python",
}


# ── Helpers ────────────────────────────────────────────────────────────────────

def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    """Return True if something is accepting connections on host:port."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _flask_alive() -> bool:
    proc = get_flask_proc()
    if proc is None or proc.poll() is not None:
        return False
    return _port_open(FLASK_PORT)


def _file_badges() -> str:
    """Return HTML pill badges for each file in generated_project."""
    badges = []
    for fname in FILE_MAP:
        fpath = GEN_DIR / fname
        if fpath.exists():
            size  = fpath.stat().st_size
            label = f"{fname} ({_human_size(size)})"
            badges.append(
                f'<span style="background:rgba(52,211,153,.15);border:1px solid '
                f'rgba(52,211,153,.4);color:#34d399;padding:4px 10px;border-radius:20px;'
                f'font-size:.72rem;margin:3px;display:inline-block">✓ {label}</span>'
            )
        else:
            badges.append(
                f'<span style="background:rgba(148,163,184,.08);border:1px solid '
                f'rgba(148,163,184,.2);color:#94a3b8;padding:4px 10px;border-radius:20px;'
                f'font-size:.72rem;margin:3px;display:inline-block">○ {fname}</span>'
            )
    return "".join(badges)


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n}{unit}"
        n //= 1024
    return f"{n}MB"


# ── Page layout ────────────────────────────────────────────────────────────────

st.markdown("""
<style>
body, [data-testid="stAppViewContainer"] { background: #0a0e1a; }
.hero-title {
    font-family: 'Orbitron', 'Segoe UI', sans-serif;
    font-size: clamp(1.8rem, 4vw, 3rem);
    font-weight: 900; text-transform: uppercase; letter-spacing: .05em;
    color: #e8f4ff; margin: 1.5rem 0 .5rem;
}
.hero-title span { color: #06ffd6; }
.hero-sub { color: rgba(139,163,199,.75); font-size: .95rem; margin-bottom: 1.5rem; }
.badge-row { margin: 1rem 0; }
.status-dot-ok  { display:inline-block;width:10px;height:10px;border-radius:50%;
                  background:#00ff88;box-shadow:0 0 8px #00ff88;margin-right:8px; }
.status-dot-off { display:inline-block;width:10px;height:10px;border-radius:50%;
                  background:#ef4444;margin-right:8px; }
.server-box { background:rgba(0,255,136,.06);border:1px solid rgba(0,255,136,.2);
              border-radius:10px;padding:14px 20px;margin:1rem 0;font-size:.9rem; }
.server-box-off { background:rgba(239,68,68,.06);border:1px solid rgba(239,68,68,.2);
                  border-radius:10px;padding:14px 20px;margin:1rem 0;font-size:.9rem; }
.error-box { background:rgba(239,68,68,.06);border:1px solid rgba(239,68,68,.3);
             border-radius:8px;padding:12px 16px;margin:.5rem 0;
             font-family:monospace;font-size:.75rem;color:#fca5a5;
             max-height:200px;overflow-y:auto;white-space:pre-wrap; }
</style>
""", unsafe_allow_html=True)

# ── Top badge ─────────────────────────────────────────────────────────────────
st.markdown("""
<div style="margin-top:1rem">
  <span style="background:rgba(6,255,214,.08);border:1px solid rgba(6,255,214,.25);
    color:#06ffd6;padding:5px 16px;border-radius:100px;font-size:.65rem;
    letter-spacing:.18em;text-transform:uppercase">⊕ LIVE GENERATED PROJECT</span>
</div>
""", unsafe_allow_html=True)

# ── Hero heading ───────────────────────────────────────────────────────────────
st.markdown("""
<div class="hero-title">YOUR <span>APP IS READY</span></div>
<div class="hero-sub">
  Preview the AI-generated web application live, or explore its source code below.
</div>
""", unsafe_allow_html=True)

# ── Execution mode badge ───────────────────────────────────────────────────────
st.markdown("""
<div style="font-size:.8rem;color:rgba(139,163,199,.6);margin-bottom:.5rem">
  Execution mode:
  <span style="color:#06ffd6;font-weight:600">&#x21BB; Direct Process</span>
</div>
""", unsafe_allow_html=True)

# ── File badges ────────────────────────────────────────────────────────────────
st.markdown(f'<div class="badge-row">{_file_badges()}</div>', unsafe_allow_html=True)

# ── Ensure generated_project exists and is complete ───────────────────────────
if not GEN_DIR.exists() or not (GEN_DIR / "app.py").exists():
    st.warning("⚠️  No generated project found yet. Run the pipeline first.")
    if st.button("🔙 Back to DevVerse"):
        st.switch_page("DevVerse.py")
    st.stop()

_ensure_complete_app(GEN_DIR)

# ── Server status + controls ───────────────────────────────────────────────────
alive = _flask_alive()

if alive:
    st.markdown(f"""
    <div class="server-box">
      <span class="status-dot-ok"></span>
      <strong>Server running at localhost:{FLASK_PORT}</strong>
    </div>
    """, unsafe_allow_html=True)
else:
    st.markdown(f"""
    <div class="server-box-off">
      <span class="status-dot-off"></span>
      <strong>Server is not running</strong> — click Start Server below.
    </div>
    """, unsafe_allow_html=True)

    # Show last crash log if present
    if LOG_PATH.exists():
        log_txt = LOG_PATH.read_text(encoding="utf-8", errors="replace").strip()
        if log_txt:
            st.markdown("**Flask startup log:**")
            st.markdown(f'<div class="error-box">{log_txt[-1500:]}</div>',
                        unsafe_allow_html=True)

# ── Action buttons ─────────────────────────────────────────────────────────────
col_open, col_start, col_stop, col_back = st.columns([2, 1, 1, 1])

with col_open:
    st.link_button(
        f"↗ Open in New Tab",
        FLASK_URL,
        disabled=not alive,
        help=f"Opens {FLASK_URL} in a new browser tab.",
    )

with col_start:
    if st.button("▶ Start Server", disabled=alive, use_container_width=True):
        with st.spinner(f"Starting Flask on port {FLASK_PORT}…"):
            proc = launch_flask_app(GEN_DIR)
        if proc is not None and _port_open(FLASK_PORT):
            st.success(f"🚀 Flask started on port {FLASK_PORT}")
        else:
            st.error("❌ Flask failed to start. See log above.")
        st.rerun()

with col_stop:
    if st.button("⏹ Stop Server", disabled=not alive, use_container_width=True):
        proc = get_flask_proc()
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        st.info("Server stopped.")
        st.rerun()

with col_back:
    if st.button("🔙 Back", use_container_width=True):
        st.switch_page("DevVerse.py")

st.divider()

# ── Source code viewer ─────────────────────────────────────────────────────────
st.markdown("### Source Code")

tab_labels = [f"📄 {f}" for f in FILE_MAP if (GEN_DIR / f).exists()]
available  = [(f, lang) for f, lang in FILE_MAP.items() if (GEN_DIR / f).exists()]

if not available:
    st.warning("No source files found in generated_project/.")
else:
    tabs = st.tabs(tab_labels)
    for tab, (fname, lang) in zip(tabs, available):
        with tab:
            content = (GEN_DIR / fname).read_text(encoding="utf-8", errors="replace")
            st.code(content, language=lang)

st.divider()

# ── Run Tests ──────────────────────────────────────────────────────────────────
test_file = GEN_DIR / "test_app.py"
if test_file.exists():
    st.markdown("### Run Tests")
    if st.button("🧪 Run pytest", use_container_width=False):
        with st.spinner("Running tests…"):
            result = subprocess.run(
                [sys.executable, "-m", "pytest", str(test_file),
                 "-v", "--tb=short", "--no-header"],
                cwd=str(GEN_DIR),
                capture_output=True,
                text=True,
                timeout=60,
            )
        output = result.stdout + result.stderr
        if result.returncode == 0:
            st.success("✅ All tests passed!")
        else:
            st.warning(f"⚠️ Tests finished with return code {result.returncode}")
        st.code(output, language="text")