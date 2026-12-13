import uvicorn
from app.config import API_TOKEN, HOST, PORT

if __name__ == "__main__":
    print(f"\n  Панель: http://localhost:{PORT}/?token={API_TOKEN}\n")
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning")
