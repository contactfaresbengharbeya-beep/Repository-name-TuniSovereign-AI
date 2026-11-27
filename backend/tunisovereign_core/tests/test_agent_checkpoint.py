"""
Week 3 tests - conversation memory in PostgreSQL (agent/medguard_checkpoint.py): persistence, thread identifiers
and, above all, ISOLATION between users and between conversations.
These tests use the real PostgreSQL test database (the same one as the rest of the suite).
"""
import pytest

from agent.medguard_agent import MedGuardAgent
from agent.medguard_checkpoint import ConversationError, postgres_checkpointer, thread_id_for
from backend.tunisovereign_core.models import OnChainZKReceipt
from contracts.audit_chain import AuditChain

from .week3_helpers import prepare_metformin_scenario


@pytest.fixture
def saver(db):
    """
    A PostgreSQL checkpointer on the test database. The saved checkpoints are removed after every test.
    The tests read the LangGraph tables through the saver's OWN connection (never through Django's test
    transaction), otherwise Django's open transaction would hold a lock that blocks the clean-up.
    """
    with postgres_checkpointer() as postgres_saver:
        postgres_saver.conn.execute("SET lock_timeout = '10s'")  # fail fast instead of waiting forever
        yield postgres_saver
        postgres_saver.conn.execute("TRUNCATE checkpoint_writes, checkpoint_blobs, checkpoints")


@pytest.fixture(scope="module")
def chain():
    return AuditChain.local_test_chain()


def config_for(user, label="default"):
    return {"configurable": {"thread_id": thread_id_for(user, label)}}


# =============================================================================================================
# Thread identifiers
# =============================================================================================================
def test_the_thread_id_is_stable_and_built_from_the_user_id(world):
    admin = world.users.admin
    assert thread_id_for(admin) == thread_id_for(admin, "default") == f"medguard:u{admin.pk}:default"
    assert thread_id_for(admin, "planning-2026_11") == f"medguard:u{admin.pk}:planning-2026_11"


def test_two_users_with_the_same_conversation_name_get_different_threads(world):
    assert thread_id_for(world.users.coop_kas, "mine") != thread_id_for(world.users.coop_sfa, "mine")


@pytest.mark.parametrize("bad_label", ["", " ", "a b", "../other", "u1:default", "x" * 41, "é", None, 5])
def test_unsafe_conversation_names_are_refused(world, bad_label):
    with pytest.raises(ConversationError):
        thread_id_for(world.users.admin, bad_label)


def test_anonymous_and_inactive_users_have_no_thread(world):
    with pytest.raises(ConversationError):
        thread_id_for(None)
    world.users.admin.is_active = False
    with pytest.raises(ConversationError):
        thread_id_for(world.users.admin)


# =============================================================================================================
# Persistence in PostgreSQL
# =============================================================================================================
def test_the_langgraph_tables_live_in_the_projects_own_database(saver):
    row = saver.conn.execute("SELECT to_regclass('public.checkpoints') AS a, to_regclass('public.checkpoint_writes') AS b").fetchone()
    assert row["a"] is not None and row["b"] is not None


def test_a_conversation_survives_a_restart(world):
    """New checkpointer, new agent object, same database: the memory is still there."""
    user = world.users.admin
    with postgres_checkpointer() as first_saver:
        MedGuardAgent(user, first_saver).ask("What is the stock of metformin?")
    # ---- "restart": everything above is closed and thrown away ----
    with postgres_checkpointer() as second_saver:
        agent = MedGuardAgent(user, second_saver)
        assert [turn["intent"] for turn in agent.history()] == ["STOCK"]
        reply = agent.ask("compare it between regions")  # "it" = the medication of the first session
        assert reply["ok"] and "Taken from our earlier conversation: medication" in reply["answer"]
        assert len(agent.history()) == 2
        second_saver.conn.execute("TRUNCATE checkpoint_writes, checkpoint_blobs, checkpoints")


def test_checkpoints_are_really_stored_in_postgres(saver, world):
    user = world.users.admin
    MedGuardAgent(user, saver).ask("What is the stock of metformin?")
    saved = list(saver.list(config_for(user)))
    assert len(saved) >= 5  # one checkpoint per step of the graph
    count = saver.conn.execute("SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", [thread_id_for(user)]).fetchone()["n"]
    assert count == len(saved)


def test_one_user_can_keep_separate_conversations(saver, world):
    agent = MedGuardAgent(world.users.admin, saver)
    agent.ask("stock of metformin", "plan-a")
    agent.ask("stock of metformin", "plan-a")
    agent.ask("stock of insulin", "plan-b")
    assert len(agent.history("plan-a")) == 2 and len(agent.history("plan-b")) == 1 and agent.history("never-used") == []
    # Memory does not leak between the user's own conversations either: plan-b never saw "metformin".
    assert "Which medication" in agent.ask("compare regions", "plan-c")["answer"]


def test_the_raw_question_is_not_stored_in_any_checkpoint(saver, world):
    user = world.users.admin
    MedGuardAgent(user, saver).ask("stock of metformin, patient Jane Example ZZMARKER-999")
    found = saver.conn.execute(
        "SELECT count(*) AS n FROM checkpoints WHERE metadata::text LIKE %s OR checkpoint::text LIKE %s", ["%ZZMARKER%", "%ZZMARKER%"]
    ).fetchone()["n"]
    assert found == 0
    stored = repr([c.checkpoint for c in saver.list(config_for(user))]) + repr([c.metadata for c in saver.list(config_for(user))])
    assert "ZZMARKER" not in stored and "Jane Example" not in stored


# =============================================================================================================
# Isolation between users
# =============================================================================================================
def test_another_user_cannot_read_my_conversation(saver, world):
    MedGuardAgent(world.users.coop_kas, saver).ask("stock of metformin", "shared-name")
    other = MedGuardAgent(world.users.coop_sfa, saver)
    assert other.history("shared-name") == []  # same name, different thread: nothing visible
    assert [turn["intent"] for turn in MedGuardAgent(world.users.coop_kas, saver).history("shared-name")] == ["STOCK"]


def test_my_memory_is_not_used_to_answer_another_user(saver, world):
    MedGuardAgent(world.users.coop_kas, saver).ask("stock of metformin", "shared-name")
    reply = MedGuardAgent(world.users.coop_sfa, saver).ask("compare it between regions", "shared-name")
    assert "Which medication" in reply["answer"]  # nothing was remembered for this user


def test_recommendations_remembered_for_one_user_cannot_be_recorded_by_another(saver, world, chain):
    prepare_metformin_scenario(world)
    MedGuardAgent(world.users.admin, saver, chain).ask("recommend a redistribution of metformin", "audit")
    reply = MedGuardAgent(world.users.auditor_kas, saver, chain).ask("record recommendation 1", "audit")
    assert reply["ok"] is False and "no recent redistribution recommendation" in reply["answer"]
    assert OnChainZKReceipt.objects.count() == 0


def test_a_thread_that_belongs_to_someone_else_is_refused_even_if_the_ids_collide(saver, world):
    """Defence in depth: the thread id already contains the user id, but the saved owner is checked too."""
    mine, other = world.users.coop_kas, world.users.coop_sfa
    agent = MedGuardAgent(mine, saver)
    agent.ask("stock of metformin")
    # Simulate a corrupted or forged checkpoint: my thread now says it belongs to another user.
    agent.graph.update_state(config_for(mine), {"owner_user_id": other.pk})

    reply = agent.ask("stock of metformin")
    assert reply["ok"] is False and reply["answer"] == "This conversation does not belong to your account." and reply["steps"] == []


def test_each_checkpoint_records_its_owner(saver, world):
    for user in (world.users.coop_kas, world.users.coop_sfa):
        MedGuardAgent(user, saver).ask("stock of metformin")
    for user in (world.users.coop_kas, world.users.coop_sfa):
        owners = {c.checkpoint["channel_values"].get("owner_user_id") for c in saver.list(config_for(user))}
        owners.discard(None)
        assert owners == {user.pk}
