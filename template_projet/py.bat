@echo off
rem Lance le Python du venv de l'application (seul a lxml / python-pptx / jsonschema).
rem Usage depuis la racine du projet : py.bat outils/<script>.py <arguments>
set "PYVENV=%~dp0..\..\.venv\Scripts\python.exe"
"%PYVENV%" %*
