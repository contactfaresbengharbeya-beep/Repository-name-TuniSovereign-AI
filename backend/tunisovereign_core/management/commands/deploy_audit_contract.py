"""
Deploy the Week 3 audit contract to a LOCAL blockchain node (for example Anvil) and print its address.

    python manage.py deploy_audit_contract

Needs in .env:   WEB3_RPC_URL=http://127.0.0.1:8545     (a node on this machine; public networks are refused)
Optional:        AGENT_PRIVATE_KEY=...                   (otherwise the node's first unlocked account is used)
Afterwards copy the printed address into .env as CONTRACT_ADDRESS.
"""
from django.core.management.base import BaseCommand, CommandError

from contracts.audit_chain import AuditChain, AuditChainError


class Command(BaseCommand):
    help = "Compile and deploy contracts/MedGuardAuditTrail.sol to the local node in WEB3_RPC_URL."

    def handle(self, *args, **options):
        try:
            web3, sender, private_key = AuditChain.connect_from_environment()
            chain = AuditChain.deploy(web3, sender, private_key, network_name=f"local-chain-{web3.eth.chain_id}")
        except AuditChainError as error:
            raise CommandError(str(error))

        self.stdout.write(self.style.SUCCESS("MedGuardAuditTrail deployed (the transaction receipt confirmed it)."))
        self.stdout.write(f"  network id : {chain.chain_id}")
        self.stdout.write(f"  owner      : {sender}")
        self.stdout.write(f"  address    : {chain.contract_address}")
        self.stdout.write("Put this line in your private .env file, then restart the agent:")
        self.stdout.write(f"  CONTRACT_ADDRESS={chain.contract_address}")
