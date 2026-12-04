$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "Starting Sambhav ISL AI in 100% OFFLINE Localhost Mode..." -ForegroundColor Cyan

# 1. Start ML Service (127.0.0.1:8000)
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$Root\ml_service'; python -m uvicorn app:app --host 127.0.0.1 --port 8000"

# 2. Start Spring Boot Backend (localhost:8080, offline H2 PostgreSQL-mode profile)
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$Root\backend'; `$env:PORT='8080'; `$env:SPRING_PROFILES_ACTIVE='offline'; `$env:JWT_SECRET='local-offline-dev-jwt-secret-key-2026-32bytes'; .\mvnw.cmd spring-boot:run"

# 3. Start Vite Frontend (localhost:5173)
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$Root\frontend'; npm run dev"

Write-Host "Launched all 3 services:" -ForegroundColor Green
Write-Host "  - ML Service : http://127.0.0.1:8000/health"
Write-Host "  - Backend    : http://localhost:8080/api/health"
Write-Host "  - Frontend   : http://localhost:5173"
