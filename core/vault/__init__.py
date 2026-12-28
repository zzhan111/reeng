"""ReEng Sovereign Vault v1 — portable, verifiable, zero-vendor-lock-in backup & cold restore."""
from .sovereign_vault import (
    VAULT_VERSION,
    compute_db_parity,
    export_vault,
    restore_vault,
    verify_vault,
)

__all__ = [
    'VAULT_VERSION',
    'compute_db_parity',
    'export_vault',
    'restore_vault',
    'verify_vault',
]
