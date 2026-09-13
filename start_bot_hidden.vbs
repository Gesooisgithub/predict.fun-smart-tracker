' Avvia il Predict.fun Smart Tracker in modo COMPLETAMENTE nascosto:
' nessuna finestra, nessuna icona nella barra. I log restano in data\bot.log.
' Per fermare il bot usa stop_bot.bat (o Gestione Attivita > python.exe).
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = dir
sh.Run """" & dir & "\start_bot.bat""", 0, False
