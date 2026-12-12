# Permanently save localhost SQLite database + media + APK to GitHub (auto-deploys to Render & Vercel)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "Checking Django project health..." -ForegroundColor Cyan
& "$PSScriptRoot\.venv\Scripts\python.exe" manage.py check

Write-Host "Staging localhost database (db.sqlite3), media, APK, and code..." -ForegroundColor Cyan
git add -A

$status = git status --porcelain
if ([string]::IsNullOrWhiteSpace($status)) {
    Write-Host "Everything on localhost is already committed and synced!" -ForegroundColor Green
    exit 0
}

$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
git commit -m "Sync permanent localhost database & updates ($stamp)"

Write-Host "Pushing to GitHub origin/main (Render & Vercel will update automatically)..." -ForegroundColor Cyan
git push origin main

Write-Host "Done! Localhost data is permanently saved in db.sqlite3 and synced to GitHub -> Render & Vercel." -ForegroundColor Green
