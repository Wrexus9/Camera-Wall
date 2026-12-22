using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class CameraWallLauncher
{
    [STAThread]
    private static void Main()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            string python = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            if (File.Exists(python) && File.Exists(Path.Combine(root, ".venv", ".camera-wall-ready")))
            {
                Process.Start(new ProcessStartInfo(python, "\"boot_camera_wall.py\"")
                {
                    WorkingDirectory = root,
                    UseShellExecute = false
                });
                return;
            }
            Process.Start(new ProcessStartInfo(Path.Combine(root, "Launch-Camera-Wall.cmd"))
            {
                WorkingDirectory = root,
                UseShellExecute = true
            });
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "Could not open Camera Wall",
                            MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}
