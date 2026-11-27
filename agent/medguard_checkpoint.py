"""
Week 3 agent - conversation memory (checkpointing).

A LangGraph "checkpoint" is a saved copy of the conversation state. When the same thread id is used again,
the agent continues where it stopped, even after the program was restarted.

We keep the checkpoints in the SAME PostgreSQL database as the rest of the project (LangGraph creates its own
tables: checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations).

ISOLATION: the thread id is built from the logged-in user's database id, never from text typed by the user:

        medguard:u<user id>:<conversation label>        e.g.  medguard:u7:default

The label only lets one user keep several conversations. Another user who types the same label gets a
different thread id, so conversations of different users can never meet.
"""
import re
from contextlib import contextmanager

from django.db import connection
from psycopg.conninfo import make_conninfo

CONVERSATION_LABEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class ConversationError(Exception):
    """The conversation label or the user is not acceptable."""


def thread_id_for(user, conversation_label: str = "default") -> str:
    """The stable thread id of one user's conversation."""
    if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
        raise ConversationError("Authentication required.")
    if not isinstance(conversation_label, str) or not CONVERSATION_LABEL_RE.match(conversation_label):
        raise ConversationError("The conversation name may only contain letters, digits, '-' and '_' (1 to 40 characters).")
    return f"medguard:u{user.pk}:{conversation_label}"


def postgres_connection_string() -> str:
    """Same database as Django (during tests this is the temporary test database). Never logged."""
    settings = connection.settings_dict
    return make_conninfo(
        dbname=settings["NAME"], user=settings["USER"], password=settings["PASSWORD"],
        host=settings["HOST"], port=settings["PORT"],
    )


@contextmanager
def postgres_checkpointer():
    """
    Usage:
        with postgres_checkpointer() as saver:
            agent = MedGuardAgent(user, saver)
    `setup()` creates the LangGraph tables the first time and does nothing afterwards.
    """
    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(postgres_connection_string()) as saver:
        saver.setup()
        yield saver
