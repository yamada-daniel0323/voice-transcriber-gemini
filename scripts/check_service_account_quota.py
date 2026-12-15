import os
import sys
from google.oauth2 import service_account
from googleapiclient.discovery import build

# Add parent directory to path
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(base_dir)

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

def check_sa_quota():
    _load_env_files()
    print("--- Checking Service Account Quota ---")
    
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path:
        print("Error: GOOGLE_APPLICATION_CREDENTIALS not set.")
        return
        
    if not os.path.isfile(cred_path):
        print(f"Error: Service Account file not found at {cred_path}")
        return

    print(f"Service Account File: {cred_path}")

    try:
        scopes = ["https://www.googleapis.com/auth/drive"]
        creds = service_account.Credentials.from_service_account_file(cred_path, scopes=scopes)
        service = build('drive', 'v3', credentials=creds)
        
        about = service.about().get(fields="user,storageQuota").execute()
        user = about.get('user', {})
        quota = about.get('storageQuota', {})
        
        print(f"\n[Service Account]")
        print(f"Name:  {user.get('displayName')}")
        print(f"Email: {user.get('emailAddress')}")
        
        limit = int(quota.get('limit', 0))
        usage = int(quota.get('usage', 0))
        
        def fmt(b):
            if b < 1024: return f"{b} B"
            if b < 1024**2: return f"{b/1024:.2f} KB"
            if b < 1024**3: return f"{b/1024**2:.2f} MB"
            return f"{b/1024**3:.2f} GB"
            
        print(f"\n[Storage]")
        print(f"Total Limit: {fmt(limit)}")
        print(f"Total Usage: {fmt(usage)}")
        
        if limit > 0:
            pct = (usage / limit) * 100
            print(f"Usage %:     {pct:.2f}%")
            if usage >= limit:
                print(">>> STATUS: QUOTA EXCEEDED <<<")
            else:
                print(">>> STATUS: OK <<<")
        else:
             print(">>> STATUS: Unlimited or Unknown Limit <<<")

    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    check_sa_quota()
