# Run Localhost Django Server for Browser + Mobile APK (Wi-Fi & USB)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$lanIps = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.InterfaceAlias -notlike '*Loopback*' -and $_.IPAddress -notlike '169.254.*' } |
    Select-Object -ExpandProperty IPAddress

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  PG Management Localhost Server (Permanent SQLite)  " -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "Laptop URL   : http://127.0.0.1:8000/" -ForegroundColor Green
foreach ($ip in $lanIps) {
    Write-Host "Mobile/APK   : http://$($ip):8000/" -ForegroundColor Yellow
    Write-Host "APK Download : http://$($ip):8000/download-app/" -ForegroundColor Yellow
}
Write-Host "Database     : $PSScriptRoot\db.sqlite3" -ForegroundColor Cyan
Write-Host "Press Ctrl+C to stop the server." -ForegroundColor Gray
Write-Host ""

& "$PSScriptRoot\.venv\Scripts\python.exe" manage.py migrate --noinput
& "$PSScriptRoot\.venv\Scripts\python.exe" manage.py runserver 0.0.0.0:8000
