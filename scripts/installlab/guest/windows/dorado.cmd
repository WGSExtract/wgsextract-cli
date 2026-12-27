@echo off
rem What ..\dorado.sh does, for Windows.
if "%~1"=="--version" (
    echo 1.0.0
    exit /b 0
)
set "MODEL=dna_r10.4.1_e8.2_400bps_fast@v5.0.0"
:next
if "%~1"=="" goto done
if "%~1"=="--models-directory" (
    echo [info]  - downloading %MODEL% with httplib>&2
    mkdir "%~2\%MODEL%"
    echo weights> "%~2\%MODEL%\weights.tensor"
)
shift
goto next
:done
echo @RG	ID:lab	DS:basecall_model=%MODEL%
echo read1	4	*	0	0	*	*	0	0	ACGT	5555	RG:Z:lab
