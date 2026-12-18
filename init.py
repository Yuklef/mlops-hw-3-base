from pathlib import Path
import secrets
import json

if not Path(".env").exists():
    with open(".env", "x") as f:
        for name in ["POSTGRES_PASSWORD","INTERNAL"]+[i["user_id"].upper() for i in json.load(open("data/service_state.json",encoding="utf8"))["identities"]]:
            print(name+"="+secrets.token_hex(24),file=f)
