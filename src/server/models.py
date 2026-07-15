"""Request models for the HTTP API.

Kept separate from the routes so the wire contract is readable in one place and
can be imported without pulling in FastAPI or the agent runtime.
"""
from pydantic import BaseModel


class ChatRequest(BaseModel):
    """A new user turn. `message` is natural language; `user` scopes memory/prefs;
    `conversation` selects which of the user's conversation threads it belongs to."""
    user: str = "default"
    message: str
    conversation: str = "default"


class ResumeRequest(BaseModel):
    """The answer to a pending confirmation (resumes a paused interrupt)."""
    user: str = "default"
    answer: str
    conversation: str = "default"
