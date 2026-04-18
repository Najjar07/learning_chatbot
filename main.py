from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import anthropic
import base64
import os
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="ClassroomAI API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:1234@localhost:5432/classroomai_db")


# ── Database setup ─────────────────────────────────────────────────────────────

def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    return conn


def init_db():
    conn = psycopg2.connect(DATABASE_URL)
    c = conn.cursor()

    # Subjects table — the new addition
    c.execute("""
        CREATE TABLE IF NOT EXISTS subjects (
            id         SERIAL PRIMARY KEY,
            name       TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Notes — now linked to a subject
    c.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id         SERIAL PRIMARY KEY,
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            text       TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # PDFs — now linked to a subject
    c.execute("""
        CREATE TABLE IF NOT EXISTS pdfs (
            id         SERIAL PRIMARY KEY,
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            name       TEXT NOT NULL,
            data       TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # History — now linked to a subject so each subject has its own chat
    c.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id         SERIAL PRIMARY KEY,
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            role       TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.commit()
    c.close()
    conn.close()


init_db()


# ── Helpers ────────────────────────────────────────────────────────────────────

def get_subject_or_404(c, subject_id: int):
    """Fetch a subject row or raise 404 if it doesn't exist."""
    c.execute("SELECT id, name FROM subjects WHERE id = %s", (subject_id,))
    subject = c.fetchone()
    if not subject:
        raise HTTPException(status_code=404, detail=f"Subject with id {subject_id} not found")
    return subject


def build_system_prompt(subject_id: int, subject_name: str, c):
    """Build Claude's system prompt using only notes for this subject."""
    c.execute("SELECT text FROM notes WHERE subject_id = %s ORDER BY id", (subject_id,))
    notes = c.fetchall()

    note_block = ""
    if notes:
        note_block = "\n\nTEACHER'S NOTES:\n" + "\n".join(
            f"{i+1}. {row['text']}" for i, row in enumerate(notes)
        )

    return (
        f"You are a helpful classroom assistant for the subject: {subject_name}. "
        f"Answer student questions based only on the teacher's uploaded materials "
        f"and notes for this subject. Be clear, educational, and encouraging. "
        f"If a question is outside the provided {subject_name} materials, say so "
        f"politely and suggest the student ask their teacher."
        f"{note_block}"
    )


# ── Health check ───────────────────────────────────────────────────────────────

@app.get("/")
def root():
    return {"status": "ClassroomAI API v2.0 is running"}


# ── Subject endpoints ──────────────────────────────────────────────────────────

@app.get("/subjects")
def list_subjects():
    """Return all available subjects."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        c.execute("SELECT id, name FROM subjects ORDER BY name")
        subjects = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"subjects": [{"id": r["id"], "name": r["name"]} for r in subjects]}


@app.post("/subjects")
def create_subject(name: str = Form(...)):
    """Create a new subject (e.g. Biology, History, Maths)."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            c.execute("INSERT INTO subjects (name) VALUES (%s) RETURNING id, name", (name.strip(),))
            subject = c.fetchone()
            conn.commit()
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Subject '{name}' already exists")
        c.close()
    finally:
        conn.close()
    return {"subject": {"id": subject["id"], "name": subject["name"]}}


@app.delete("/subjects/{subject_id}")
def delete_subject(subject_id: int):
    """Delete a subject and all its notes, PDFs, and chat history."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        # ON DELETE CASCADE handles notes, pdfs, history automatically
        c.execute("DELETE FROM subjects WHERE id = %s", (subject_id,))
        conn.commit()
        c.close()
    finally:
        conn.close()
    return {"message": f"Subject {subject_id} and all its data deleted"}


# ── Teacher endpoints ──────────────────────────────────────────────────────────

@app.get("/teacher/status/{subject_id}")
def get_status(subject_id: int):
    """Get all notes and PDFs for a specific subject."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        subject = get_subject_or_404(c, subject_id)
        c.execute("SELECT id, text FROM notes WHERE subject_id = %s ORDER BY id", (subject_id,))
        notes = c.fetchall()
        c.execute("SELECT id, name FROM pdfs WHERE subject_id = %s ORDER BY id", (subject_id,))
        pdfs = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {
        "subject":    {"id": subject["id"], "name": subject["name"]},
        "notes":      [{"id": r["id"], "text": r["text"]} for r in notes],
        "pdfs":       [{"id": r["id"], "name": r["name"]} for r in pdfs],
        "note_count": len(notes),
        "pdf_count":  len(pdfs)
    }


@app.post("/teacher/notes/{subject_id}")
def add_note(subject_id: int, note: str = Form(...)):
    """Add a note under a specific subject."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        c.execute(
            "INSERT INTO notes (subject_id, text) VALUES (%s, %s)",
            (subject_id, note)
        )
        conn.commit()
        c.execute("SELECT id, text FROM notes WHERE subject_id = %s ORDER BY id", (subject_id,))
        notes = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"notes": [{"id": r["id"], "text": r["text"]} for r in notes]}


@app.delete("/teacher/notes/{subject_id}/{note_id}")
def delete_note(subject_id: int, note_id: int):
    """Delete a specific note under a subject."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        c.execute("DELETE FROM notes WHERE id = %s AND subject_id = %s", (note_id, subject_id))
        conn.commit()
        c.execute("SELECT id, text FROM notes WHERE subject_id = %s ORDER BY id", (subject_id,))
        notes = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"notes": [{"id": r["id"], "text": r["text"]} for r in notes]}


@app.post("/teacher/upload-pdf/{subject_id}")
async def upload_pdf(subject_id: int, file: UploadFile = File(...)):
    """Upload a PDF under a specific subject."""
    if not file.filename.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted")
    contents = await file.read()
    b64 = base64.b64encode(contents).decode("utf-8")
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        c.execute(
            "INSERT INTO pdfs (subject_id, name, data) VALUES (%s, %s, %s)",
            (subject_id, file.filename, b64)
        )
        conn.commit()
        c.execute("SELECT id, name FROM pdfs WHERE subject_id = %s ORDER BY id", (subject_id,))
        pdfs = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"pdfs": [{"id": r["id"], "name": r["name"]} for r in pdfs]}


@app.delete("/teacher/pdf/{subject_id}/{pdf_id}")
def delete_pdf(subject_id: int, pdf_id: int):
    """Delete a specific PDF under a subject."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        c.execute("DELETE FROM pdfs WHERE id = %s AND subject_id = %s", (pdf_id, subject_id))
        conn.commit()
        c.execute("SELECT id, name FROM pdfs WHERE subject_id = %s ORDER BY id", (subject_id,))
        pdfs = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"pdfs": [{"id": r["id"], "name": r["name"]} for r in pdfs]}


# ── Student endpoints ──────────────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str


@app.post("/student/chat/{subject_id}")
def chat(subject_id: int, req: ChatRequest):
    """
    Student sends a message under a specific subject.
    Claude only sees materials and history for that subject.
    """
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        subject = get_subject_or_404(c, subject_id)

        # Save user message under this subject
        c.execute(
            "INSERT INTO history (subject_id, role, content) VALUES (%s, %s, %s)",
            (subject_id, "user", req.message)
        )
        conn.commit()

        # Load only this subject's history and PDFs
        c.execute(
            "SELECT role, content FROM history WHERE subject_id = %s ORDER BY id",
            (subject_id,)
        )
        history_rows = c.fetchall()

        c.execute(
            "SELECT data FROM pdfs WHERE subject_id = %s ORDER BY id",
            (subject_id,)
        )
        pdfs = c.fetchall()

        # Build system prompt using only this subject's notes
        system_prompt = build_system_prompt(subject_id, subject["name"], c)
        c.close()
    finally:
        conn.close()

    # Attach PDFs to the latest user message only
    api_messages = []
    for i, row in enumerate(history_rows):
        is_last = (i == len(history_rows) - 1)
        if row["role"] == "user" and is_last and pdfs:
            content = [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": p["data"]
                    }
                }
                for p in pdfs
            ]
            content.append({"type": "text", "text": row["content"]})
            api_messages.append({"role": "user", "content": content})
        else:
            api_messages.append({"role": row["role"], "content": row["content"]})

    response = client.messages.create(
        model="claude-sonnet-4-5-20250929",
        max_tokens=1000,
        system=system_prompt,
        messages=api_messages
    )

    reply = response.content[0].text

    # Save assistant reply under this subject
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        c.execute(
            "INSERT INTO history (subject_id, role, content) VALUES (%s, %s, %s)",
            (subject_id, "assistant", reply)
        )
        conn.commit()
        c.execute(
            "SELECT role, content FROM history WHERE subject_id = %s ORDER BY id",
            (subject_id,)
        )
        history_rows = c.fetchall()
        c.close()
    finally:
        conn.close()

    return {
        "subject": {"id": subject["id"], "name": subject["name"]},
        "reply":   reply,
        "history": [{"role": r["role"], "content": r["content"]} for r in history_rows]
    }


@app.get("/student/history/{subject_id}")
def get_history(subject_id: int):
    """Get chat history for a specific subject."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        get_subject_or_404(c, subject_id)
        c.execute(
            "SELECT role, content FROM history WHERE subject_id = %s ORDER BY id",
            (subject_id,)
        )
        rows = c.fetchall()
        c.close()
    finally:
        conn.close()
    return {"history": [{"role": r["role"], "content": r["content"]} for r in rows]}


@app.delete("/student/history/{subject_id}")
def clear_history(subject_id: int):
    """Clear chat history for a specific subject only."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM history WHERE subject_id = %s", (subject_id,))
        conn.commit()
        c.close()
    finally:
        conn.close()
    return {"message": f"Chat history for subject {subject_id} cleared"}