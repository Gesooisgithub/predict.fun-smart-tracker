@echo off
rem Avvia il Predict.fun Smart Tracker in una finestra console, che deve
rem restare aperta. Per l'avvio nascosto usa start_bot_hidden.vbs; per
rem fermare il bot usa stop_bot.bat. I log finiscono in data\bot.log.
cd /d "%~dp0"
title Predict.fun Smart Tracker
echo Bot avviato. NON chiudere questa finestra: chiuderla spegne il bot.
echo (Puoi ridurla a icona. I log sono in data\bot.log)
set PYTHONPATH=src
".venv\Scripts\python.exe" -m predict_tracker >> "data\bot.log" 2>&1
