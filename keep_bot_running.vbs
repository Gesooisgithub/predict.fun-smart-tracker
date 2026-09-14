' Avvia il Predict.fun Smart Tracker solo se non e' gia' in esecuzione.
' Pensato per l'Utilita' di pianificazione: all'accesso e ogni pochi minuti,
' cosi' il bot torna su da solo dopo un riavvio del PC o un crash. Se gira
' gia', questo script non fa nulla ed esce. Nessuna finestra, mai.
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)

' Il filtro e' la riga di comando, non il nome del processo: su questa
' macchina girano altri python, e vanno lasciati in pace.
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
Set running = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name = 'python.exe' OR Name = 'pythonw.exe'")
For Each p In running
  If Not IsNull(p.CommandLine) Then
    If InStr(p.CommandLine, "predict_tracker") > 0 Then WScript.Quit 0
  End If
Next

Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = dir
sh.Run """" & dir & "\start_bot.bat""", 0, False
