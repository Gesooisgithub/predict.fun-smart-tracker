@echo off
rem Ferma il Predict.fun Smart Tracker (necessario quando gira nascosto
rem via start_bot_hidden.vbs, perche' non c'e' nessuna finestra da chiudere).
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*predict_tracker*' }; if ($p) { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; Write-Host 'Bot fermato.' } else { Write-Host 'Il bot non era in esecuzione.' }"
pause
