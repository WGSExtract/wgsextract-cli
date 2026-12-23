# Clicks No in the first message box with that title that has a No button, for nsis-uninstall.test.mjs.
param([Parameter(Mandatory = $true)][string]$Title, [int]$TimeoutSeconds = 60)

$ErrorActionPreference = "Stop"
Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class Dialogs {
    delegate bool Visit(IntPtr window, IntPtr data);
    [DllImport("user32.dll")] static extern bool EnumWindows(Visit visit, IntPtr data);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr window, StringBuilder text, int size);
    [DllImport("user32.dll")] static extern IntPtr GetDlgItem(IntPtr window, int id);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    public static bool AnswerNo(string title) {
        const int No = 7;
        const uint ButtonClick = 0x00F5;
        bool answered = false;
        EnumWindows((window, data) => {
            var text = new StringBuilder(256);
            GetWindowText(window, text, text.Capacity);
            var button = GetDlgItem(window, No);
            if (text.ToString() != title || button == IntPtr.Zero) return true;
            answered = PostMessage(button, ButtonClick, IntPtr.Zero, IntPtr.Zero);
            return false;
        }, IntPtr.Zero);
        return answered;
    }
}
"@

$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
while (-not [Dialogs]::AnswerNo($Title)) {
    if ((Get-Date) -gt $deadline) { throw "No message box titled $Title." }
    Start-Sleep -Milliseconds 100
}
"answered"
