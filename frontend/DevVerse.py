"""
DevVerse.py — Main Streamlit frontend for the DevVerse AI pipeline.

Run with:
    streamlit run frontend/DevVerse.py

ARCHITECTURE:
  - run_master_crew() runs in a background daemon thread
  - Results are written to pipeline_result.json by master_agent
  - DevVerse polls that file every 2s — 100% thread-safe, no session_state
    write race conditions from the background thread
  - Flask app link uses st.link_button (new tab) — bypasses the browser's
    Private Network Access block that causes ERR_CONNECTION_REFUSED on iframes

FIXES vs previous version:
  1. _run_crew_in_background finally block no longer writes session_state
     (those writes are silently dropped in Streamlit background threads)
  2. st.rerun() called immediately after pipeline completion is detected —
     removes the one-cycle delay where the UI stays "working" after done
  3. Code tab uses language="text" — dev_code is mixed Python/HTML/CSS,
     not pure Python; forcing language="python" breaks the syntax highlight
  4. render_hero() called after session_state is fully initialised
  5. Download button for Report uses canonical "output" key with fallbacks
  6. Flask port constant imported from master_agent — single source of truth
  7. "Generated_Project" secondary page route removed — all output is shown
     inline in this page via tabs
"""

import sys
import os
import json
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import streamlit as st
from frontend.scifi_hero import log_activity, mark_agent_done, render_hero
from agents.master_agent import (
    run_master_crew,
    set_ui_hooks,
    _RESULT_FILE,
    _ERROR_FILE,
    FLASK_PORT,
)

# ── Wire UI hooks every script run ────────────────────────────────────────────
set_ui_hooks(log_activity, mark_agent_done)

# ── Page config ───────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="DevVerse AI",
    page_icon="⚡",
    layout="wide",
)

# ── Session state defaults — must come BEFORE render_hero() ──────────────────
_DEFAULTS = {
    "project_initialized": False,
    "crew_running":        False,
    "requirements_text":   "",
    "thread_started":      False,
    # scifi_hero state — initialised here so render_hero() never KeyErrors
    "dv_log":     [],
    "dv_active":  None,
    "dv_started": False,
}
for key, default in _DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = default


# ── Background worker ─────────────────────────────────────────────────────────
def _run_crew_in_background(requirements: str):
    """
    Runs in a daemon thread.

    IMPORTANT: Do NOT write to st.session_state here.
    Cross-thread session_state writes are silently dropped by Streamlit.
    The result/error file approach is the only safe handoff mechanism.
    """
    try:
        run_master_crew(requirements)
    except Exception as e:
        # master_agent already writes _ERROR_FILE; this is just console logging
        print(f"[background thread] pipeline error: {e}")
    # ── No session_state writes here — they would be silently dropped ──────


# ── File-based result helpers ─────────────────────────────────────────────────
def _read_result() -> dict | None:
    """Returns parsed result dict if pipeline_result.json exists, else None."""
    try:
        if _RESULT_FILE.exists():
            return json.loads(_RESULT_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _read_error() -> str | None:
    """Returns error string if pipeline_error.txt exists, else None."""
    try:
        if _ERROR_FILE.exists():
            txt = _ERROR_FILE.read_text(encoding="utf-8").strip()
            return txt if txt else None
    except Exception:
        pass
    return None


# ── Hero / live terminal — after session state is ready ───────────────────────
render_hero()

# ── Upload UI — only shown before pipeline starts ────────────────────────────
if not st.session_state.project_initialized:
    st.markdown("### Upload your requirements")
    uploaded = st.file_uploader(
        "Upload RFP / Requirements PDF or TXT",
        type=["pdf", "txt"],
        key="rfp_uploader",
    )
    if uploaded:
        if st.button("⚡ Initialize Dev Pod", type="primary"):
            # Read file content NOW — uploaded file object won't survive st.rerun()
            raw_bytes = uploaded.read()
            try:
                req_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                req_text = raw_bytes.decode("latin-1", errors="replace")

            st.session_state.requirements_text   = req_text
            st.session_state.project_initialized = True
            st.session_state.crew_running        = True
            st.session_state.thread_started      = False

            # Clear any output from a previous run
            _RESULT_FILE.unlink(missing_ok=True)
            _ERROR_FILE.unlink(missing_ok=True)
            st.session_state.dv_log     = []
            st.session_state.dv_active  = None
            st.session_state.dv_started = False
            st.rerun()


# ── Start background thread exactly once per pipeline run ────────────────────
if (
    st.session_state.crew_running
    and not st.session_state.thread_started
    and not _RESULT_FILE.exists()
    and not _ERROR_FILE.exists()
):
    st.session_state.thread_started = True
    t = threading.Thread(
        target=_run_crew_in_background,
        args=(st.session_state.requirements_text,),
        daemon=True,
    )
    t.start()


# ── Poll loop — checks the result FILE, not session_state ────────────────────
result   = _read_result()
err_text = _read_error()

if st.session_state.crew_running and result is None and err_text is None:
    st.info("🤖 Agents are working… terminal updates live above. Results appear automatically.")
    time.sleep(2)
    st.rerun()

# ── Stop running flag when pipeline finishes (from main Streamlit thread) ────
if (result is not None or err_text is not None) and st.session_state.crew_running:
    st.session_state.crew_running   = False
    st.session_state.thread_started = False
    st.rerun()   # ← immediately refresh to show results/error without extra poll cycle


# ── Error display ─────────────────────────────────────────────────────────────
if err_text:
    st.error(f"❌ Pipeline error: {err_text}")
    if st.button("🔄 Try Again"):
        _RESULT_FILE.unlink(missing_ok=True)
        _ERROR_FILE.unlink(missing_ok=True)
        st.session_state.crew_running   = True
        st.session_state.thread_started = False
        st.session_state.dv_log         = []
        st.session_state.dv_active      = None
        st.session_state.dv_started     = False
        st.rerun()


# ── Results ───────────────────────────────────────────────────────────────────
if result:
    st.success("✅ Pipeline complete — all 5 agents finished successfully.")

    # Flask link button — opens new tab, bypasses Private Network Access block
    flask_url = result.get("flask_url", f"http://localhost:{FLASK_PORT}")
    st.link_button(
        f"🚀 Open Generated Flask App  →  localhost:{FLASK_PORT}",
        flask_url,
        help="Opens in a new browser tab. The app auto-refreshes sensor data every 5 seconds.",
    )

    st.divider()

    # ── Agent output tabs ─────────────────────────────────────────────────────
    tab_stories, tab_arch, tab_code, tab_tests, tab_report = st.tabs([
        "📋 User Stories",
        "🏗️ Architecture",
        "💻 Code",
        "🧪 Tests",
        "📑 Report",
    ])

    with tab_stories:
        content = result.get("user_stories", "").strip()
        if content:
            st.text(content)
        else:
            st.warning("Business Analyst returned no output.")

    with tab_arch:
        content = result.get("architecture", "").strip()
        if content:
            if "```mermaid" in content:
                # Split on mermaid fences and render each diagram block properly
                parts = content.split("```mermaid")
                if parts[0].strip():
                    st.text(parts[0].strip())
                for part in parts[1:]:
                    segs = part.split("```", 1)
                    st.markdown(f"```mermaid\n{segs[0].strip()}\n```")
                    if len(segs) > 1 and segs[1].strip():
                        st.text(segs[1].strip())
            else:
                st.text(content)
        else:
            st.warning("Design Architect returned no output.")

    with tab_code:
        content = result.get("code", "").strip()
        if content:
            # Use "text" not "python" — output contains mixed Python/HTML/CSS FILE: blocks
            st.code(content, language="text")
            # Optionally show individual extracted files if they exist
            gen_dir = Path(__file__).parent.parent / "generated_project"
            if gen_dir.exists():
                file_map = {
                    "app.py":                   "python",
                    "templates/index.html":     "html",
                    "templates/vibration.html": "html",
                    "templates/power.html":     "html",
                    "templates/priority.html":  "html",
                    "static/style.css":         "css",
                }
                available = [(f, lang) for f, lang in file_map.items()
                             if (gen_dir / f).exists()]
                if available:
                    st.markdown("**Extracted files:**")
                    for fname, lang in available:
                        with st.expander(f"📄 {fname}"):
                            st.code(
                                (gen_dir / fname).read_text(encoding="utf-8"),
                                language=lang,
                            )
        else:
            st.warning("Developer returned no output.")

    with tab_tests:
        content = result.get("tests", "").strip()
        if content:
            st.code(content, language="python")
        else:
            st.warning("QA Engineer returned no output.")

    with tab_report:
        # "output" is the canonical key; "report_text" is the old-schema fallback
        content = (
            result.get("output")
            or result.get("report_text")
            or result.get("report")
            or ""
        ).strip()
        if content:
            st.text(content)
        else:
            st.warning("Report Writer returned no output.")

    st.divider()

    # ── Download buttons ──────────────────────────────────────────────────────
    st.markdown("#### Download outputs")
    c1, c2, c3, c4, c5 = st.columns(5)

    report_content = (
        result.get("output")
        or result.get("report_text")
        or result.get("report")
        or ""
    )

    with c1:
        st.download_button(
            "📥 User Stories",
            data=result.get("user_stories", ""),
            file_name="User_Stories.txt",
            mime="text/plain",
        )
    with c2:
        st.download_button(
            "📥 Architecture",
            data=result.get("architecture", ""),
            file_name="System_Design.txt",
            mime="text/plain",
        )
    with c3:
        st.download_button(
            "📥 Code",
            data=result.get("code", ""),
            file_name="Implementation_Code.txt",
            mime="text/plain",
        )
    with c4:
        st.download_button(
            "📥 Tests",
            data=result.get("tests", ""),
            file_name="Test_Cases.txt",
            mime="text/plain",
        )
    with c5:
        st.download_button(
            "📥 Report",
            data=report_content,
            file_name="Project_Report.txt",
            mime="text/plain",
        )

    st.divider()

    # ── Reset ─────────────────────────────────────────────────────────────────
    if st.button("🔄 Reset — Run New Project"):
        _RESULT_FILE.unlink(missing_ok=True)
        _ERROR_FILE.unlink(missing_ok=True)
        for key, default in _DEFAULTS.items():
            st.session_state[key] = default
        st.rerun()