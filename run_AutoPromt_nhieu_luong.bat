@echo off
chcp 65001 >nul
setlocal
title AutoPromt - nhieu luong song song

REM ======================================================================
REM  Chay AutoPromt voi so slot song song ghi de (mac dinh goi la 5).
REM
REM  LUU Y (do 19/11/2026): server Veo3 chan CUNG o 5 job cung luc, du client
REM  khai bao bao nhieu. Gui 6 job trong 1 message: 5 chay, 1 xep hang cho.
REM  Nen file nay chi de THU NGHIEM / do tai, KHONG tang duoc san luong.
REM  Muon tang san luong that: them license vao pool (moi license = 5 slot rieng).
REM
REM  Cach dung:
REM    run_AutoPromt_nhieu_luong.bat        -> 20 luong
REM    run_AutoPromt_nhieu_luong.bat 10     -> 10 luong
REM
REM  So luong thuc te = min(o "So luong xu ly cung luc" trong app, so nay).
REM  Nho mo app va dat o luong tuong ung truoc khi bam Chay.
REM ======================================================================

set "SLOTS=%~1"
if "%SLOTS%"=="" set "SLOTS=20"

echo.
echo ==========================================================
echo   KHOI DONG AUTOPROMPT - %SLOTS% LUONG SONG SONG
echo   (goi goc cua server: 5 luong / tai khoan)
echo ==========================================================
echo.

REM Ghi de so slot phia client. Bo dong nay de quay ve hanh vi goc.
set "VEO3_SLOTS=%SLOTS%"

python "%~dp0AutoPromt.py"
if %errorlevel% neq 0 (
    echo.
    echo Ung dung thoat voi loi (code %errorlevel%).
    pause
)
