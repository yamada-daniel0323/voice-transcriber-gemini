import os
import sys

# Add parent directory to path to import gdocs
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(base_dir)

# Manually load .env files like app.py does
def _load_env_files():
    for name in [".env.local", ".env"]:
        path = os.path.join(base_dir, name)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if not s or s.startswith("#"): continue
                        if "=" not in s: continue
                        k, v = s.split("=", 1)
                        os.environ[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass

_load_env_files()

from gdocs import load_oauth_credentials
from googleapiclient.discovery import build

def check_quota():
    
    print(f"CWD: {os.getcwd()}")
    token_path = os.getenv("GOOGLE_OAUTH_TOKEN_PATH", os.path.join(os.getcwd(), ".cache", "google_oauth_token.json"))
    print(f"Looking for token at: {token_path}")
    if os.path.exists(token_path):
        print("Token file found.")
    else:
        print("Token file NOT found.")

    print("--- Checking Google Drive Quota ---")
    creds = load_oauth_credentials()
    if not creds:
        print("Error: No OAuth credentials found.")
        print("Please open the app in your browser and log in with Google first.")
        return

    try:
        service = build('drive', 'v3', credentials=creds)
        about = service.about().get(fields="user,storageQuota").execute()
        
        user = about.get('user', {})
        quota = about.get('storageQuota', {})
        
        print(f"\n[Account]")
        print(f"Name:  {user.get('displayName')}")
        print(f"Email: {user.get('emailAddress')}")
        
        limit = int(quota.get('limit', 0))
        usage = int(quota.get('usage', 0))
        usage_drive = int(quota.get('usageInDrive', 0))
        usage_trash = int(quota.get('usageInDriveTrash', 0))
        
        def fmt(b):
            if b < 1024: return f"{b} B"
            if b < 1024**2: return f"{b/1024:.2f} KB"
            if b < 1024**3: return f"{b/1024**2:.2f} MB"
            return f"{b/1024**3:.2f} GB"

        print(f"\n[Storage]")
        print(f"Total Limit: {fmt(limit)}")
        print(f"Total Usage: {fmt(usage)}")
        print(f"  - Drive: {fmt(usage_drive)}")
        print(f"  - Trash: {fmt(usage_trash)}")
        
        if limit > 0:
            pct = (usage / limit) * 100
            print(f"Usage %:     {pct:.2f}%")
            
            if usage >= limit:
                print("\n>>> STATUS: QUOTA EXCEEDED <<<")
                print("The API is rejecting requests because usage >= limit.")
                if usage_trash > 0:
                    print("Tip: You have files in Trash. Emptying Trash might resolve this.")
            else:
                print("\n>>> STATUS: OK (Quota available) <<<")
        else:
            print("\n>>> STATUS: Unlimited or Unknown Limit <<<")

    except Exception as e:
        print(f"Error calling Google Drive API: {e}")

if __name__ == "__main__":
    check_quota()
