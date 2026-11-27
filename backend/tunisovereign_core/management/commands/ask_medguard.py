"""
Talk to the Tunihara-MedGuard LangGraph agent from the terminal.

    python manage.py ask_medguard --username auditor_kas "What is the stock of metformin?"
    python manage.py ask_medguard --username auditor_kas            (interactive chat, empty line = quit)

This is a LOCAL OPERATOR tool: whoever can run manage.py on the server chooses the account. The agent then has
exactly the rights of that account (role and facility scope from Week 1) and the conversation is saved in
PostgreSQL under that account only. It is not a public endpoint.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from agent.medguard_agent import MedGuardAgent
from agent.medguard_checkpoint import postgres_checkpointer
from contracts.audit_chain import AuditChain, AuditChainError


class Command(BaseCommand):
    help = "Ask the MedGuard agent a question as an existing user."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True, help="The account the agent acts as (its role and scope apply).")
        parser.add_argument("question", nargs="?", default="", help="Leave empty for an interactive chat.")
        parser.add_argument("--conversation", default="default", help="Conversation name (letters, digits, - and _).")
        parser.add_argument("--show-steps", action="store_true", help="Also print the graph nodes that ran.")

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(username=options["username"], is_active=True).first()
        if user is None:
            raise CommandError("No active user with that username.")
        audit_chain = self._audit_chain()

        with postgres_checkpointer() as saver:
            agent = MedGuardAgent(user, saver, audit_chain)
            if options["question"]:
                self._ask(agent, options["question"], options)
                return
            self.stdout.write(f"MedGuard agent for {user.username} ({user.role}). Empty line to quit.")
            while True:
                question = input("> ").strip()
                if not question:
                    return
                self._ask(agent, question, options)

    def _audit_chain(self):
        try:
            chain = AuditChain.from_environment()
        except AuditChainError as error:
            self.stderr.write(f"Audit blockchain disabled: {error}")
            return None
        if chain is None:
            self.stderr.write("Audit blockchain not configured (WEB3_RPC_URL / CONTRACT_ADDRESS): recording is disabled.")
        return chain

    def _ask(self, agent, question, options):
        reply = agent.ask(question, options["conversation"])
        self.stdout.write(reply["answer"])
        if options["show_steps"]:
            self.stdout.write("[steps] " + " -> ".join(reply["steps"]))
