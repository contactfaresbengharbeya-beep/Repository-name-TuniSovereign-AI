"""
manage.py mcp_token --username agent_service --minutes 60

Prints a short-lived JWT access token for an existing, active account. Put it in the environment variable
MEDGUARD_MCP_TOKEN before starting the MCP server. The server then acts as that account, so the Week 1
role and facility rules decide what the tools may show.

The token is a credential: it is printed once to the terminal, never stored and never logged.
It expires after the given number of minutes (maximum 4 hours; the normal login token lasts 15 minutes).

Security notes
* Anyone who can run this command (shell + database access) can already act as any user, so it adds no new
  power, but it skips the password step: run it only on a machine you trust.
* The MCP server runs as ONE account, so every client that reaches it acts as this user. Use the stdio
  transport only. Do not expose the server over HTTP/SSE without request-level authentication.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from rest_framework_simplejwt.tokens import AccessToken

MAX_MINUTES = 4 * 60  # a long-lived token is a long-lived risk: 4 hours is enough for a work session


class Command(BaseCommand):
    help = "Print a short-lived access token for the MCP server (set it as MEDGUARD_MCP_TOKEN)."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True, help="existing active account the MCP server will act as")
        parser.add_argument("--minutes", type=int, default=60, help=f"token lifetime, 1-{MAX_MINUTES} (default 60)")

    def handle(self, *args, **options):
        minutes = options["minutes"]
        if not 1 <= minutes <= MAX_MINUTES:
            raise CommandError(f"--minutes must be between 1 and {MAX_MINUTES}.")

        user = get_user_model().objects.filter(username=options["username"], is_active=True).first()
        if user is None:
            raise CommandError("No active user with that username.")

        token = AccessToken.for_user(user)
        token.set_exp(lifetime=timedelta(minutes=minutes))
        # Same custom claims as the login endpoint, so everything that reads claims keeps working.
        token["role"] = user.role
        token["governorate"] = user.governorate
        token["facility_id"] = str(user.facility_id) if user.facility_id else ""

        self.stderr.write(f"Token for '{user.username}' ({user.role}), valid {minutes} minutes. Keep it secret.")
        self.stdout.write(str(token))
