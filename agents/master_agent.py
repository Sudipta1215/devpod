"""
Master Agent — CrewAI Orchestrator for DevVerse.
─────────────────────────────────────────────────────────────────────────
FIXES:
  1. FLASK_PORT = 5000 — single source of truth, used in app.py template,
     task description, fallback app, and result dict flask_url.
  2. launch_flask_app() is PUBLIC — called by master_agent AND by
     Generated_Project.py so both paths use the same launcher.
  3. Flask stdout/stderr written to generated_project/flask_error.log —
     Generated_Project.py surfaces this when the server fails to start.
  4. _install_requirements() runs pip install before launching Flask so
     SQLAlchemy / other deps are present even in a fresh venv.
  5. All legacy result dict keys retained (ba_text, dev_code, etc.) so
     the main DevVerse.py (outside frontend/) keeps working unchanged.
  6. Uses PostgreSQL-backed upload_text (core.s3_storage) — no AWS S3.
  7. tools=[] on BA/Design/Tester/Report — prevents Groq tool_use_failed.
─────────────────────────────────────────────────────────────────────────
"""

from __future__ import annotations

import os
import re
import sys
import json
import time
import shutil
import subprocess
import textwrap
import uuid
from pathlib import Path

from crewai import Agent, Task, Crew, Process, LLM
from crewai.tools import tool

from core.memory_graph import add_edge, add_node
from core.rag_engine import rag_query, refresh_knowledge_base, _load_groq_key
from core.responsible_ai import filter_input, filter_output, reset_shap_tracker
from core.s3_storage import upload_text
from core.artifacts import save_artifact, load_artifact

# ── Paths ──────────────────────────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).parent.parent.absolute()
_OUTPUTS_DIR  = _PROJECT_ROOT / "outputs"
_RESULT_FILE  = _PROJECT_ROOT / "pipeline_result.json"
_ERROR_FILE   = _PROJECT_ROOT / "pipeline_error.txt"

_MODEL_FAST  = "llama-3.1-8b-instant"
_MODEL_SMART = "llama-3.3-70b-versatile"

# ── Single source of truth for Flask port ─────────────────────────────────────
# Generated_Project.py imports this constant — do not change it here without
# also updating the import in Generated_Project.py.
FLASK_PORT = 5000

# ── UI Hooks ───────────────────────────────────────────────────────────────────
_log_fn  = lambda agent_key, msg: None
_done_fn = lambda agent_key: None


def set_ui_hooks(log_fn, done_fn):
    global _log_fn, _done_fn
    _log_fn  = log_fn
    _done_fn = done_fn


def _log(agent_key: str, msg: str):
    try:
        _log_fn(agent_key, msg)
    except Exception:
        pass


def _done(agent_key: str):
    try:
        _done_fn(agent_key)
    except Exception:
        pass


# ── LLM Factory ────────────────────────────────────────────────────────────────

def _build_llm(model: str, max_tokens: int = 1024) -> LLM:
    api_key = _load_groq_key()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not found. Get one at https://console.groq.com/keys")
    return LLM(
        model=f"groq/{model}",
        api_key=api_key,
        temperature=0.3,
        max_tokens=min(max_tokens, 1500),
    )


# ── RAG Tools ──────────────────────────────────────────────────────────────────

def _rag_query(prompt: str, collection: str) -> str:
    safe_prompt, blocked, _ = filter_input(prompt, stage="RAG_Query")
    if blocked:
        return safe_prompt
    answer = rag_query(
        question=safe_prompt + "\n\nReturn ONLY 3-5 relevant items. Be concise.",
        collection=collection,
        system_role="You are a software engineering expert. Use only local KB data.",
    )
    safe_answer, _, _ = filter_output(answer, stage="RAG_Response")
    return safe_answer


@tool("requirements_kb")
def requirements_rag(prompt: str) -> str:
    """Query the requirements knowledge base."""
    return _rag_query(prompt, "requirements")


@tool("architecture_kb")
def architecture_rag(prompt: str) -> str:
    """Query the architecture knowledge base."""
    return _rag_query(prompt, "architecture")


@tool("code_kb")
def code_rag(prompt: str) -> str:
    """Query the implementation code knowledge base for Flask patterns."""
    return _rag_query(prompt, "code")


@tool("testing_kb")
def testing_rag(prompt: str) -> str:
    """Query the testing knowledge base."""
    return _rag_query(prompt, "testing")


@tool("reports_kb")
def reports_rag(prompt: str) -> str:
    """Query the reports knowledge base."""
    return _rag_query(prompt, "reports")


# ── Agent Factories ────────────────────────────────────────────────────────────

def _make_business_analyst(llm: LLM) -> Agent:
    return Agent(
        role="Business Analyst",
        goal="Analyse requirements and produce 5-8 detailed Agile user stories with acceptance criteria.",
        backstory=(
            "You are an experienced Business Analyst specialising in Agile software development. "
            "You translate raw business requirements into precise, testable user stories. "
            "All context is in the task description. No tools needed. Output under 400 words."
        ),
        llm=llm, tools=[], verbose=True,
        allow_delegation=False, max_iter=2, handle_parsing_errors=True,
    )


def _make_design_architect(llm: LLM) -> Agent:
    return Agent(
        role="Design Architect",
        goal="Convert user stories into a clear system architecture with a valid Mermaid diagram.",
        backstory=(
            "You are a senior software architect. "
            "All context in task description. No tools needed. Output under 300 words."
        ),
        llm=llm, tools=[], verbose=True,
        allow_delegation=False, max_iter=2, handle_parsing_errors=True,
    )


def _make_developer(llm: LLM) -> Agent:
    return Agent(
        role="Senior Full-Stack Developer",
        goal="Generate a complete, immediately-runnable Flask web application. Output ONLY FILE: blocks.",
        backstory=textwrap.dedent(f"""\
            You are an expert full-stack engineer who writes production-quality Flask code.

            Output format ONLY:
            FILE: <filename>
            ```<lang>
            <code>
            ```

            Rules:
            - FILE: header on its own line, no leading spaces.
            - Code inside fenced blocks only.
            - No text outside FILE: blocks.
            - Flask app MUST end with:
              if __name__ == "__main__":
                  app.run(host="0.0.0.0", port={FLASK_PORT}, debug=True)
            - Use Flask + SQLAlchemy (sqlite).
            - Set DATABASE URI before db=SQLAlchemy(app).
            - Init DB with: with app.app_context(): db.create_all()
            - NO flask-wtf. Every route must have a unique function name.
            - Premium SaaS-style CSS — minimum 400 lines.
            - Write real working code, no placeholder comments.
        """),
        llm=llm, tools=[code_rag], verbose=True,
        allow_delegation=False, max_iter=3, handle_parsing_errors=True,
    )


def _make_tester(llm: LLM) -> Agent:
    return Agent(
        role="QA Engineer",
        goal="Write a comprehensive, executable pytest test suite for the Flask app.",
        backstory=(
            "You are a senior QA engineer specialising in Python Flask testing. "
            "Output ONLY valid Python code, no markdown fences, no prose. "
            "All context in task description. No tools needed."
        ),
        llm=llm, tools=[], verbose=True,
        allow_delegation=False, max_iter=2, handle_parsing_errors=True,
    )


def _make_report_writer(llm: LLM) -> Agent:
    return Agent(
        role="Senior Technical Report Writer",
        goal="Compile all outputs into a structured 10-section corporate project report.",
        backstory=(
            "You are a senior consultant writing executive-level project reports. "
            "All content is in the task description. No tools needed. Under 600 words."
        ),
        llm=llm, tools=[], verbose=True,
        allow_delegation=False, max_iter=2, handle_parsing_errors=True,
    )


# ── Task Factories ─────────────────────────────────────────────────────────────

def _make_ba_task(agent: Agent, requirements: str) -> Task:
    safe_req, _, _ = filter_input(requirements, stage="BA")
    return Task(
        description=textwrap.dedent(f"""\
            Analyze these requirements and produce 5-8 Agile user stories.

            REQUIREMENTS:
            {safe_req[:2000].strip()}

            FORMAT each story exactly as:
            Story N: <short title>
            As a <role>, I want to <action>, so that <benefit>.
            Acceptance Criteria:
            - <criterion 1>
            - <criterion 2>
            - <criterion 3>

            Rules:
            - Plain English only. No markdown headings. No code blocks.
            - Each story must be specific and testable.
            - Do NOT include technical implementation details.
        """),
        expected_output="5-8 Agile user stories with acceptance criteria.",
        agent=agent,
    )


def _make_design_task(agent: Agent, ba_text: str) -> Task:
    return Task(
        description=textwrap.dedent(f"""\
            From these user stories, produce a system architecture document under 300 words.

            USER STORIES:
            {ba_text[:800].strip()}

            Output must have EXACTLY these 3 sections:
            1. SYSTEM OVERVIEW — 2-3 sentences.
            2. COMPONENTS — bullet list of key components, one sentence each.
            3. ARCHITECTURE DIAGRAM — a single valid Mermaid flowchart:

            ```mermaid
            flowchart TD
                User["User Browser"] --> Frontend["Frontend / HTML+JS"]
                Frontend --> API["Flask REST API"]
                API --> DB["SQLite / Database"]
            ```

            DIAGRAM RULES:
            - Start: ```mermaid, first line: flowchart TD
            - Only --> arrows. Node labels with spaces MUST be quoted.
            - Plain text only. No extra headings. No HTML.
        """),
        expected_output="System architecture document with Mermaid diagram. Under 300 words.",
        agent=agent,
    )


def _make_dev_task(agent: Agent, design_text: str, requirements: str) -> Task:
    return Task(
        description=textwrap.dedent(f"""\
            Generate a complete Flask web application using the system design below.
            Output FILE: blocks ONLY — no explanations, no prose anywhere.

            SYSTEM DESIGN:
            {design_text[:600].strip()}

            REQUIREMENTS SUMMARY:
            {requirements[:300].strip()}

            OUTPUT RULES:
            1. Output ONLY FILE: blocks — no text outside them.
            2. Format each block as:
               FILE: <relative/path>
               ```<lang>
               <complete file content>
               ```
            3. Always produce ALL of:
               - app.py
               - requirements.txt
               - static/style.css  (minimum 400 lines of premium SaaS CSS)
               - templates/*.html  (one HTML file per route)

            BACKEND (app.py):
            - Flask + SQLAlchemy (sqlite).
            - Set app.config["SQLALCHEMY_DATABASE_URI"] BEFORE db = SQLAlchemy(app).
            - Init DB: with app.app_context(): db.create_all()  ← at bottom of file.
            - NO flask-wtf. NO @app.before_first_request.
            - Use request.form.get("field") for all form data.
            - Every route function MUST have a unique name.
            - LAST LINE: if __name__ == "__main__": app.run(host="0.0.0.0", port={FLASK_PORT}, debug=True)

            FRONTEND:
            - Premium SaaS-style UI. CSS minimum 400 lines. Fail if under 400.
            - Separate HTML for every route.
            - Auth pages: split-screen layout.
        """),
        expected_output=f"Complete Flask app as FILE: blocks. Port {FLASK_PORT}.",
        agent=agent,
    )


def _make_test_task(agent: Agent, dev_code: str) -> Task:
    app_snippet = _extract_app_py_snippet(dev_code)
    return Task(
        description=textwrap.dedent(f"""\
            Write an executable pytest test suite for the Flask app.
            Output ONLY valid Python — NO markdown, NO prose, NO ``` fences.

            APP CODE (app.py excerpt):
            {app_snippet[:600].strip()}

            Start with EXACTLY:
            import pytest, json, time
            from app import app, db

            FIXTURES:
            @pytest.fixture(scope="module")
            def test_app():
                app.config["TESTING"] = True
                app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
                with app.app_context():
                    db.create_all()
                    yield app
                    db.drop_all()

            @pytest.fixture
            def client(test_app):
                return test_app.test_client()

            INCLUDE TESTS FOR:
            1. SMOKE: app creation, home page returns 200.
            2. UNIT: GET every route, none return 500.
            3. AUTH: register -> login -> logout if auth routes exist.
            4. DATABASE: model CRUD if SQLAlchemy models exist.
            5. EDGE CASES: empty fields, very long input (1000+ chars).
            Every test must have a clear docstring.
            Use try/except ImportError to skip if models are not present.
        """),
        expected_output="Executable pytest file covering all routes and edge cases.",
        agent=agent,
    )


def _make_report_task(agent: Agent, ba_text: str, design_text: str,
                      dev_code: str, test_cases: str) -> Task:
    return Task(
        description=textwrap.dedent(f"""\
            Compile all agent outputs into a professional 10-section corporate report.

            SECTIONS (all required):
            1. Executive Summary       2. Project Overview
            3. Functional Requirements 4. System Architecture
            5. Technology Stack        6. Implementation Overview
            7. Testing Strategy        8. Quality Assurance Results
            9. Future Improvements     10. Conclusion

            --- USER STORIES ---
            {ba_text[:400]}

            --- ARCHITECTURE ---
            {design_text[:400]}

            --- CODE SUMMARY ---
            {dev_code[:250]}

            --- TESTS ---
            {test_cases[:250]}

            Rules: Professional tone. Clear section headers. No markdown. No code blocks.
        """),
        expected_output="Full corporate project report with all 10 sections.",
        agent=agent,
    )


# ── Helpers ────────────────────────────────────────────────────────────────────

def _extract_app_py_snippet(dev_code: str) -> str:
    m = re.search(
        r'FILE:\s*app\.py.*?```[a-zA-Z]*\s*\n(.*?)\n\s*```',
        dev_code, re.DOTALL | re.IGNORECASE
    )
    return m.group(1).strip() if m else dev_code[:600]


def _task_output_to_str(raw) -> str:
    if raw is None:
        return ""
    text = str(raw)
    text = re.sub(r'\x1b\[[0-9;]*m', '', text)   # strip ANSI
    m = re.search(r'\n\n(.+)', text, re.DOTALL)
    if m and len(m.group(1)) > 20:
        text = m.group(1)
    return text.strip()


# ── File Extraction ────────────────────────────────────────────────────────────

def _extract_files(text: str, gen_dir: Path) -> list[str]:
    headers = list(re.compile(r'^FILE:\s*(.+)$', re.MULTILINE).finditer(text))
    if not headers:
        return []
    created = []
    for i, m in enumerate(headers):
        fname = m.group(1).strip()
        raw   = text[m.end(): headers[i+1].start() if i+1 < len(headers) else len(text)]
        fm    = re.search(r'```[a-zA-Z]*\s*\n(.*?)\n\s*```', raw, re.DOTALL)
        content = fm.group(1).strip() if fm else raw.strip()
        if not fname or not content:
            continue
        try:
            fpath = (gen_dir / fname).resolve()
            fpath.relative_to(gen_dir.resolve())
        except ValueError:
            print(f"⚠️  Skipping unsafe path: {fname}")
            continue
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content + "\n", encoding="utf-8")
        print(f"✅ Created: {fname}  ({len(content)} chars)")
        created.append(fname)
    return created


# ── Fallback App ───────────────────────────────────────────────────────────────

def _ensure_complete_app(gen_dir: Path) -> None:
    """Write any missing files so Flask always has something valid to serve."""
    tmpl = gen_dir / "templates"
    stat = gen_dir / "static"
    tmpl.mkdir(parents=True, exist_ok=True)
    stat.mkdir(parents=True, exist_ok=True)

    # requirements.txt — always ensure flask is listed
    req_txt = gen_dir / "requirements.txt"
    if not req_txt.exists():
        req_txt.write_text("flask\nflask-sqlalchemy\n", encoding="utf-8")
    else:
        existing = req_txt.read_text(encoding="utf-8").lower()
        additions = []
        if "flask" not in existing:
            additions.append("flask")
        if "flask-sqlalchemy" not in existing and "flask_sqlalchemy" not in existing:
            additions.append("flask-sqlalchemy")
        if additions:
            with open(req_txt, "a", encoding="utf-8") as f:
                f.write("\n" + "\n".join(additions) + "\n")

    # app.py fallback
    app_py = gen_dir / "app.py"
    if not app_py.exists():
        print("⚠️  app.py missing — writing fallback.")
        app_py.write_text(textwrap.dedent(f"""\
            import random
            from flask import Flask, render_template
            app = Flask(__name__)

            CHASSIS = ["Front-Left", "Front-Right", "Rear-Left", "Rear-Right", "Centre"]
            SUBS    = ["Engine", "Brakes", "Lighting", "Infotainment", "Sensors"]
            PRIS    = ["Critical", "High", "Medium", "Low", "Low"]

            def vib():
                rows = []
                for p in CHASSIS:
                    hz = round(random.uniform(0, 150), 1)
                    rows.append({{"point": p, "hz": hz,
                        "status": "OK" if hz < 80 else "WARNING" if hz < 120 else "ALERT"}})
                return rows

            def pwr():
                rows = []
                for s in SUBS:
                    a = round(random.uniform(1, 25), 2)
                    rows.append({{"sub": s, "amps": a,
                        "status": "OK" if a < 15 else "OVERLOAD"}})
                return rows

            def pri():
                return [{{"sub": s, "priority": p}} for s, p in zip(SUBS, PRIS)]

            @app.route("/")
            def index():
                return render_template("index.html", vib=vib(), pwr=pwr())

            @app.route("/vibration")
            def vibration():
                return render_template("vibration.html", rows=vib())

            @app.route("/power")
            def power():
                return render_template("power.html", rows=pwr())

            @app.route("/priority")
            def priority():
                return render_template("priority.html", rows=pri())

            if __name__ == "__main__":
                app.run(host="0.0.0.0", port={FLASK_PORT}, debug=True)
        """), encoding="utf-8")

    # style.css fallback
    if not (stat / "style.css").exists():
        (stat / "style.css").write_text(textwrap.dedent("""\
            body { font-family: sans-serif; max-width: 960px; margin: 40px auto;
                   padding: 0 20px; background: #f8f9fa; }
            nav  { background: #4f46e5; padding: 12px 20px; border-radius: 8px;
                   margin-bottom: 24px; }
            nav a { color: #fff; text-decoration: none; margin-right: 20px; font-weight: 600; }
            h1   { color: #4f46e5; }
            table { width: 100%; border-collapse: collapse; background: #fff;
                    border-radius: 8px; overflow: hidden;
                    box-shadow: 0 2px 8px rgba(0,0,0,.07); }
            th   { background: #4f46e5; color: #fff; padding: 12px 16px; text-align: left; }
            td   { padding: 10px 16px; border-bottom: 1px solid #eee; }
            .OK       { color: #16a34a; font-weight: 700; }
            .WARNING  { color: #d97706; font-weight: 700; }
            .ALERT, .OVERLOAD { color: #dc2626; font-weight: 700; }
            .Critical { color: #dc2626; font-weight: 700; }
            .High     { color: #d97706; font-weight: 700; }
            .Medium   { color: #2563eb; font-weight: 700; }
            .Low      { color: #6b7280; }
        """), encoding="utf-8")

    NAV = ('<nav><a href="/">Dashboard</a><a href="/vibration">Vibration</a>'
           '<a href="/power">Power</a><a href="/priority">Priority</a></nav>')

    defaults = {
        "index.html": textwrap.dedent(f"""\
            <!DOCTYPE html><html lang="en">
            <head><meta charset="UTF-8"><meta http-equiv="refresh" content="5">
            <title>Dashboard</title><link rel="stylesheet" href="/static/style.css"></head>
            <body>{NAV}<h1>System Dashboard</h1>
            <h2>Vibration</h2>
            <table><tr><th>Point</th><th>Hz</th><th>Status</th></tr>
            {{% for r in vib %}}<tr><td>{{{{r.point}}}}</td><td>{{{{r.hz}}}}</td>
            <td class="{{{{r.status}}}}">{{{{r.status}}}}</td></tr>{{% endfor %}}
            </table>
            <h2 style="margin-top:28px">Power</h2>
            <table><tr><th>Subsystem</th><th>Amps</th><th>Status</th></tr>
            {{% for r in pwr %}}<tr><td>{{{{r.sub}}}}</td><td>{{{{r.amps}}}}</td>
            <td class="{{{{r.status}}}}">{{{{r.status}}}}</td></tr>{{% endfor %}}
            </table></body></html>
        """),
        "vibration.html": textwrap.dedent(f"""\
            <!DOCTYPE html><html lang="en">
            <head><meta charset="UTF-8"><meta http-equiv="refresh" content="5">
            <title>Vibration</title><link rel="stylesheet" href="/static/style.css"></head>
            <body>{NAV}<h1>Chassis Vibration Monitor</h1>
            <table><tr><th>Chassis Point</th><th>Hz</th><th>Status</th></tr>
            {{% for r in rows %}}<tr><td>{{{{r.point}}}}</td><td>{{{{r.hz}}}}</td>
            <td class="{{{{r.status}}}}">{{{{r.status}}}}</td></tr>{{% endfor %}}
            </table></body></html>
        """),
        "power.html": textwrap.dedent(f"""\
            <!DOCTYPE html><html lang="en">
            <head><meta charset="UTF-8"><meta http-equiv="refresh" content="5">
            <title>Power</title><link rel="stylesheet" href="/static/style.css"></head>
            <body>{NAV}<h1>Power Distribution Monitor</h1>
            <table><tr><th>Subsystem</th><th>Amps</th><th>Status</th></tr>
            {{% for r in rows %}}<tr><td>{{{{r.sub}}}}</td><td>{{{{r.amps}}}}</td>
            <td class="{{{{r.status}}}}">{{{{r.status}}}}</td></tr>{{% endfor %}}
            </table></body></html>
        """),
        "priority.html": textwrap.dedent(f"""\
            <!DOCTYPE html><html lang="en">
            <head><meta charset="UTF-8">
            <title>Priority</title><link rel="stylesheet" href="/static/style.css"></head>
            <body>{NAV}<h1>Subsystem Priority</h1>
            <table><tr><th>Subsystem</th><th>Priority</th></tr>
            {{% for r in rows %}}<tr><td>{{{{r.sub}}}}</td>
            <td class="{{{{r.priority}}}}">{{{{r.priority}}}}</td></tr>{{% endfor %}}
            </table></body></html>
        """),
    }
    for fname, content in defaults.items():
        fpath = tmpl / fname
        if not fpath.exists():
            print(f"⚠️  {fname} missing — writing fallback.")
            fpath.write_text(content, encoding="utf-8")


# ── Flask Launcher (PUBLIC — used by master_agent AND Generated_Project.py) ───

_flask_proc: subprocess.Popen | None = None


def _kill_port(port: int) -> None:
    """Best-effort kill of any process occupying port."""
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    pid = line.split()[-1]
                    subprocess.run(
                        ["taskkill", "/F", "/PID", pid],
                        capture_output=True, timeout=5
                    )
        else:
            subprocess.run(
                ["fuser", "-k", f"{port}/tcp"],
                capture_output=True, timeout=5
            )
    except Exception:
        pass


def _install_requirements(gen_dir: Path) -> None:
    """pip-install requirements.txt inside generated_project."""
    req = gen_dir / "requirements.txt"
    if not req.exists():
        return
    print("📦 Installing generated_project dependencies…")
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(req), "-q",
             "--disable-pip-version-check"],
            timeout=120, check=False
        )
        print("✅ Dependencies installed.")
    except Exception as e:
        print(f"⚠️  pip install warning (non-fatal): {e}")


def launch_flask_app(gen_dir: Path) -> subprocess.Popen | None:
    """
    Launch the Flask app in generated_project/.
    PUBLIC — imported and called by pages/Generated_Project.py.

    Returns the live Popen object, or None if startup failed.
    Stdout+stderr are written to generated_project/flask_error.log.
    """
    global _flask_proc
    gen_dir  = Path(gen_dir)
    app_py   = gen_dir / "app.py"
    log_path = gen_dir / "flask_error.log"

    if not app_py.exists():
        print("❌ Cannot launch Flask — app.py not found.")
        return None

    # Terminate previous instance if still alive
    if _flask_proc and _flask_proc.poll() is None:
        _flask_proc.terminate()
        try:
            _flask_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _flask_proc.kill()
        time.sleep(0.5)

    _kill_port(FLASK_PORT)
    _install_requirements(gen_dir)

    env = os.environ.copy()
    env["FLASK_ENV"]   = "development"
    env["FLASK_DEBUG"] = "0"   # debug=True inside app.py; this prevents reloader double-fork

    try:
        with open(log_path, "w", encoding="utf-8") as log_fh:
            _flask_proc = subprocess.Popen(
                [sys.executable, "-u", str(app_py)],
                cwd=str(gen_dir),
                env=env,
                stdout=log_fh,
                stderr=log_fh,
            )

        # Give Flask up to 3 seconds to start
        for _ in range(6):
            time.sleep(0.5)
            if _flask_proc.poll() is not None:
                break   # crashed early

        if _flask_proc.poll() is None:
            print(f"🚀 Flask running at http://localhost:{FLASK_PORT}  (PID {_flask_proc.pid})")
            return _flask_proc
        else:
            log_txt = log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
            print(f"❌ Flask crashed on startup. Log:\n{log_txt}")
            return None

    except Exception as e:
        print(f"❌ Failed to launch Flask: {e}")
        return None


def get_flask_proc() -> subprocess.Popen | None:
    """Return the current Flask Popen (used by Generated_Project.py)."""
    return _flask_proc


# ── Retry Helper ───────────────────────────────────────────────────────────────

def _kickoff_with_backoff(crew: Crew):
    for attempt, wait in enumerate([30, 90, 180], 1):
        try:
            return crew.kickoff()
        except Exception as e:
            msg = str(e).lower()
            if any(x in msg for x in ["rate limit", "429", "tpm", "rpm",
                                       "rate_limit_exceeded", "serviceunavailable"]):
                print(f"\n⚠️  Rate limit (attempt {attempt}/3). Waiting {wait}s…\n")
                time.sleep(wait)
            else:
                raise
    raise RuntimeError("Crew failed after 3 rate-limit retries.")


def _run_single_agent(agent: Agent, task: Task, label: str) -> str:
    crew = Crew(
        agents=[agent], tasks=[task],
        process=Process.sequential, max_rpm=2, verbose=True,
    )
    result = _kickoff_with_backoff(crew)
    if result is None:
        return f"[{label}: no result]"
    raw_outputs = getattr(result, "tasks_output", None)
    raw  = _task_output_to_str(raw_outputs[0]) if raw_outputs else _task_output_to_str(result)
    safe, _, _ = filter_output(raw, stage=label)
    return safe or f"[{label}: empty after filter]"


# ── Master Crew Entry Point ────────────────────────────────────────────────────

def run_master_crew(requirements: str) -> dict:
    """
    Run the full 5-agent SDLC pipeline and return a result dict.

    Canonical result keys (new DevVerse.py in frontend/ uses these):
        status, output, user_stories, architecture, code, tests, flask_url

    Legacy result keys (main DevVerse.py outside frontend/ uses these):
        ba_text, design_text, dev_code, test_cases, report_text

    Both sets are included so either DevVerse.py path works without changes.
    """
    _RESULT_FILE.unlink(missing_ok=True)
    _ERROR_FILE.unlink(missing_ok=True)

    try:
        reset_shap_tracker()

        safe_req, blocked, score = filter_input(requirements, stage="RFP_Upload")
        if blocked:
            raise ValueError(
                f"RFP blocked by Responsible AI filter (toxicity score: {score:.2f}). "
                "Please upload cleaner requirements."
            )

        _OUTPUTS_DIR.mkdir(exist_ok=True)

        # ── Build LLMs ──────────────────────────────────────────────────────
        ba_llm     = _build_llm(_MODEL_FAST,  700)
        design_llm = _build_llm(_MODEL_SMART, 700)
        dev_llm    = _build_llm(_MODEL_SMART, 1500)
        test_llm   = _build_llm(_MODEL_FAST,  600)
        report_llm = _build_llm(_MODEL_SMART, 900)

        # ── Stage 1 — Business Analyst ───────────────────────────────────────
        _log("ba", "Analysing requirements, generating user stories…")
        ba_agent = _make_business_analyst(ba_llm)
        ba_text  = _run_single_agent(ba_agent, _make_ba_task(ba_agent, safe_req), "BA")
        _log("ba", ba_text[:300] + ("…" if len(ba_text) > 300 else ""))
        _done("ba")
        print(f"\n{'='*60}\n✅ BA done ({len(ba_text)} chars)\n{'='*60}\n")

        # ── Stage 2 — Design Architect ───────────────────────────────────────
        _log("design", "Generating system architecture & Mermaid diagram…")
        design_agent = _make_design_architect(design_llm)
        design_txt   = _run_single_agent(
            design_agent, _make_design_task(design_agent, ba_text), "Design"
        )
        _log("design", design_txt[:300] + ("…" if len(design_txt) > 300 else ""))
        _done("design")
        print(f"\n{'='*60}\n✅ Design done ({len(design_txt)} chars)\n{'='*60}\n")

        # ── Stage 3 — Developer ──────────────────────────────────────────────
        _log("dev", "Generating full-stack Flask application…")
        dev_agent = _make_developer(dev_llm)
        dev_code  = _run_single_agent(
            dev_agent, _make_dev_task(dev_agent, design_txt, safe_req), "Dev"
        )
        _log("dev", "Code generation complete ✓")
        _done("dev")
        print(f"\n{'='*60}\n✅ Dev done ({len(dev_code)} chars)\n{'='*60}\n")

        # ── Stage 4 — QA Tester ─────────────────────────────────────────────
        _log("test", "Writing pytest test suite…")
        test_agent = _make_tester(test_llm)
        test_cases = _run_single_agent(
            test_agent, _make_test_task(test_agent, dev_code), "Test"
        )
        _log("test", test_cases[:300] + ("…" if len(test_cases) > 300 else ""))
        _done("test")
        print(f"\n{'='*60}\n✅ Test done ({len(test_cases)} chars)\n{'='*60}\n")

        # ── Stage 5 — Report Writer ──────────────────────────────────────────
        _log("report", "Compiling 10-section corporate project report…")
        report_agent = _make_report_writer(report_llm)
        report_txt   = _run_single_agent(
            report_agent,
            _make_report_task(report_agent, ba_text, design_txt, dev_code, test_cases),
            "Report",
        )
        _log("report", report_txt[:300] + ("…" if len(report_txt) > 300 else ""))
        _done("report")
        print(f"\n{'='*60}\n✅ Report done ({len(report_txt)} chars)\n{'='*60}\n")

        # ── Persist to disk + PostgreSQL ─────────────────────────────────────
        file_map = {
            "User_Stories.txt":        ba_text,
            "System_Design.txt":       design_txt,
            "Implementation_Code.txt": dev_code,
            "Test_Cases.txt":          test_cases,
            "Project_Report.txt":      report_txt,
        }
        for fname, content in file_map.items():
            (_OUTPUTS_DIR / fname).write_text(content, encoding="utf-8")
            (_PROJECT_ROOT / fname).write_text(content, encoding="utf-8")
            try:
                upload_text(content, f"artifacts/{fname}")
                print(f"✅ DB upload OK: artifacts/{fname}")
            except Exception as e:
                print(f"⚠️  DB upload warning ({fname}): {e}")

        # ── Memory graph ─────────────────────────────────────────────────────
        arch_node = {"id": f"arch_{uuid.uuid4().hex}", "type": "architecture", "content": design_txt}
        code_node = {"id": f"code_{uuid.uuid4().hex}", "type": "code",         "content": dev_code}
        add_node(arch_node); add_node(code_node)
        add_edge({"from": arch_node["id"], "to": code_node["id"], "relation": "implemented_by"})

        # ── Artifacts ────────────────────────────────────────────────────────
        save_artifact("analysis",       "user_stories",   {"stories":      ba_text,    "source": "business_analyst"})
        save_artifact("architecture",   "system_design",  {"architecture": design_txt, "source": "design_architect"})
        save_artifact("implementation", "generated_code", {"code":         dev_code,   "source": "developer"})
        save_artifact("testing",        "test_suite",     {"tests":        test_cases, "source": "qa_engineer"})
        save_artifact("reports",        "project_report", {"report":       report_txt, "source": "report_writer"})

        # ── Extract FILE: blocks → generated_project/ ────────────────────────
        gen_dir = _PROJECT_ROOT / "generated_project"
        shutil.rmtree(gen_dir, ignore_errors=True)
        gen_dir.mkdir(parents=True, exist_ok=True)
        created = _extract_files(dev_code, gen_dir)
        if not created:
            print("⚠️  No FILE: blocks extracted — using built-in fallback app.")
        _ensure_complete_app(gen_dir)

        # Write test_app.py if the tester produced valid Python
        if test_cases and not test_cases.startswith("["):
            (gen_dir / "test_app.py").write_text(test_cases, encoding="utf-8")

        # ── Launch Flask ─────────────────────────────────────────────────────
        launch_flask_app(gen_dir)

        # ── Rebuild KB ───────────────────────────────────────────────────────
        try:
            refresh_knowledge_base()
        except Exception as e:
            print(f"⚠️  KB refresh warning: {e}")

        # ── Build result dict (both canonical + legacy keys) ──────────────────
        result = {
            # Canonical keys (frontend/DevVerse.py)
            "status":       "completed",
            "output":       report_txt,
            "user_stories": ba_text,
            "architecture": design_txt,
            "code":         dev_code,
            "tests":        test_cases,
            "flask_url":    f"http://localhost:{FLASK_PORT}",
            # Legacy keys (main DevVerse.py at project root / outside frontend/)
            "ba_text":      ba_text,
            "design_text":  design_txt,
            "dev_code":     dev_code,
            "test_cases":   test_cases,
            "report_text":  report_txt,
        }

        _RESULT_FILE.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        print(f"✅ pipeline_result.json written → {_RESULT_FILE}")
        return result

    except Exception as exc:
        _ERROR_FILE.write_text(str(exc), encoding="utf-8")
        print(f"❌ Pipeline failed: {exc}")
        raise