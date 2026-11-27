"""
Week 3 tests - the two management commands (they run against the PostgreSQL TEST database).
"""
import io

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from agent.medguard_checkpoint import postgres_checkpointer


@pytest.fixture
def clean_checkpoints(db):
    yield
    with postgres_checkpointer() as saver:  # remove what the command saved, so other tests start clean
        saver.conn.execute("SET lock_timeout = '10s'")
        saver.conn.execute("TRUNCATE checkpoint_writes, checkpoint_blobs, checkpoints")


def run_ask(**options):
    out, err = io.StringIO(), io.StringIO()
    call_command("ask_medguard", stdout=out, stderr=err, **options)
    return out.getvalue(), err.getvalue()


def test_ask_medguard_answers_as_the_chosen_user(world, clean_checkpoints, monkeypatch):
    monkeypatch.delenv("WEB3_RPC_URL", raising=False)
    monkeypatch.delenv("CONTRACT_ADDRESS", raising=False)
    out, err = run_ask(username="coop_kas", question="stock of metformin", conversation="cli-test", show_steps=True)
    assert "KAS-PHA-01-A10BA02" in out and "KAS-HOP-01" not in out  # the pharmacist's scope applies
    assert "[steps] analyze_request -> select_tool -> execute_tool -> interpret_result -> final_response" in out
    assert "not configured" in err  # the blockchain is optional, and the operator is told it is off


def test_ask_medguard_refuses_unknown_and_inactive_users(world, clean_checkpoints):
    with pytest.raises(CommandError, match="No active user"):
        run_ask(username="nobody", question="stock")
    world.users.coop_kas.is_active = False
    world.users.coop_kas.save()
    with pytest.raises(CommandError, match="No active user"):
        run_ask(username="coop_kas", question="stock")


def test_ask_medguard_keeps_the_conversation_in_postgres(world, clean_checkpoints, monkeypatch):
    monkeypatch.delenv("WEB3_RPC_URL", raising=False)
    run_ask(username="nat_admin", question="stock of metformin", conversation="memory")
    out, _ = run_ask(username="nat_admin", question="compare it between regions", conversation="memory")  # a second command run
    assert "Taken from our earlier conversation: medication" in out


def test_deploy_command_refuses_public_networks(monkeypatch):
    monkeypatch.setenv("WEB3_RPC_URL", "https://mainnet.example.org/rpc")
    with pytest.raises(CommandError, match="localhost"):
        call_command("deploy_audit_contract", stdout=io.StringIO())


def test_deploy_command_reports_a_missing_node(monkeypatch):
    monkeypatch.setenv("WEB3_RPC_URL", "http://127.0.0.1:1")
    with pytest.raises(CommandError, match="Cannot reach"):
        call_command("deploy_audit_contract", stdout=io.StringIO())
