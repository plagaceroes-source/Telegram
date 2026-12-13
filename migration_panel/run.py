import uvicorn
from app.config import API_TOKEN, HOST, PORT, PUBLIC_MODE

if __name__ == "__main__":
    if not PUBLIC_MODE:
        print(f"\n  Панель: http://localhost:{PORT}/?token={API_TOKEN}\n")
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning",
                proxy_headers=True, forwarded_allow_ips="*")
