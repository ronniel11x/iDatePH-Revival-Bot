#!/usr/bin/env python3
"""
hash_passwords.py — Convert plaintext passwords in .env.admin to bcrypt hashes.

This one-time migration script reads the current .env.admin file, detects any
plaintext passwords (those NOT starting with $2b$ or $2a$), hashes them with
bcrypt, and writes the updated file back.

Usage:
    python3 hash_passwords.py

After running, your .env.admin will contain bcrypt hashes instead of plaintext
passwords. The original file is backed up as .env.admin.bak.

Security Fix #1: This is part of the credential security hardening to ensure
passwords are never stored in a recoverable format.
"""

import os
import sys
import shutil
from datetime import datetime

try:
    import bcrypt
except ImportError:
    print("❌ bcrypt is not installed. Install it with:")
    print("   pip3 install bcrypt")
    sys.exit(1)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_ADMIN_PATH = os.path.join(SCRIPT_DIR, ".env.admin")


def hash_passwords():
    """Read .env.admin, hash plaintext passwords, write back."""
    if not os.path.exists(ENV_ADMIN_PATH):
        print(f"❌ File not found: {ENV_ADMIN_PATH}")
        sys.exit(1)

    with open(ENV_ADMIN_PATH, "r", encoding="utf-8") as f:
        original_lines = f.readlines()

    new_lines = []
    changed_count = 0

    for line in original_lines:
        stripped = line.strip()

        # Preserve comments and blank lines
        if not stripped or stripped.startswith("#"):
            new_lines.append(line)
            continue

        if ":" not in stripped:
            new_lines.append(line)
            continue

        # Parse:  username:password_or_hash[:role]
        parts = stripped.split(":", 1)
        username = parts[0].strip()
        rest = parts[1] if len(parts) > 1 else ""

        # Detect if already a bcrypt hash
        if rest.startswith("$2b$") or rest.startswith("$2a$"):
            print(f"  ✅ {username:20s} — already hashed, skipping")
            new_lines.append(line)
            continue

        # Split password and role
        subparts = rest.rsplit(":", 1)
        plaintext_pass = subparts[0].strip()
        role = subparts[1].strip() if len(subparts) > 1 else "admin"

        if not plaintext_pass:
            new_lines.append(line)
            continue

        # Hash the password with bcrypt (cost factor 12)
        hashed = bcrypt.hashpw(
            plaintext_pass.encode("utf-8"),
            bcrypt.gensalt(rounds=12)
        ).decode("utf-8")

        new_line = f"{username}:{hashed}:{role}\n"
        new_lines.append(new_line)
        changed_count += 1
        print(f"  🔒 {username:20s} — hashed successfully")

    if changed_count == 0:
        print("\n✅ All passwords are already hashed. Nothing to do.")
        return

    # Create backup
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = f"{ENV_ADMIN_PATH}.pre-hash-{ts}.bak"
    shutil.copy2(ENV_ADMIN_PATH, backup_path)
    print(f"\n📁 Backup saved: {backup_path}")

    # Write updated file
    with open(ENV_ADMIN_PATH, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    print(f"✅ Done! Hashed {changed_count} password(s) in {ENV_ADMIN_PATH}")
    print("\n⚠️  Restart the bot for changes to take effect:")
    print("   pm2 restart discord-bot")


if __name__ == "__main__":
    print("🔒 Password Hashing Tool for .env.admin")
    print("=" * 45)
    hash_passwords()
