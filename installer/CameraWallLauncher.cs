using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Forms;

internal static class CameraWallLauncher
{
    private const uint SearchDllDirectory = 0x00000100;
    private const uint SearchDefaultDirectories = 0x00001000;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr LoadLibraryEx(string filename, IntPtr file, uint flags);

    [DllImport("kernel32.dll", CharSet = CharSet.Ansi, ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr GetProcAddress(IntPtr module, string name);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int PythonMain(int argc,
        [MarshalAs(UnmanagedType.LPArray, ArraySubType = UnmanagedType.LPWStr)] string[] argv);

    [STAThread]
    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            string python = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            if (File.Exists(python) && File.Exists(Path.Combine(root, ".venv", ".camera-wall-ready")))
            {
                return RunDesktop(root, python, args);
            }
            Process.Start(new ProcessStartInfo(Path.Combine(root, "Launch-Camera-Wall.cmd"))
            {
                Arguments = Array.IndexOf(args, "--demo") >= 0 ? "--demo" : "",
                WorkingDirectory = root,
                UseShellExecute = true
            });
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "Could not open Camera Wall",
                            MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static int RunDesktop(string root, string python, string[] args)
    {
        // Run Tk in the branded executable. Explorer can then use that
        // executable for the running taskbar button and any new pin.
        string library = Path.Combine(root, "runtime", "python3.dll");
        IntPtr module = LoadLibraryEx(library, IntPtr.Zero, SearchDllDirectory | SearchDefaultDirectories);
        if (module == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error());
        IntPtr entry = GetProcAddress(module, "Py_Main");
        if (entry == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error());

        // Windows CPython's virtual-environment launcher uses this value to
        // locate pyvenv.cfg and make sys.executable point at the venv's Python.
        Environment.SetEnvironmentVariable("__PYVENV_LAUNCHER__", python);
        Directory.SetCurrentDirectory(root);
        string[] argv = new string[args.Length + 3];
        argv[0] = python;
        argv[1] = Path.Combine(root, "boot_camera_wall.py");
        Array.Copy(args, 0, argv, 2, args.Length);
        var run = (PythonMain)Marshal.GetDelegateForFunctionPointer(entry, typeof(PythonMain));
        return run(argv.Length - 1, argv);
    }
}
