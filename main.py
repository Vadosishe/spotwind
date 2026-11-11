import uvicorn
import logging
import sys
from config import HOST, PORT

if sys.stdout:
    sys.stdout.reconfigure(encoding='utf-8')

if __name__ == "__main__":
    print("=" * 65)
    print("SpotChecker - Мониторинг и прогноз ветра (Вологодская область)")
    print(f"Сервер запускается на: http://localhost:{PORT}")
    print("=" * 65)
    uvicorn.run("app:app", host=HOST, port=PORT, log_level="info")
