// Entrada de Windows estable. La lógica actual vive en el checkout; no se copia.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class ShokoBootstrap
{
    // Escape de argumentos de CreateProcess, incluidos espacios y barras finales.
    private static string Quote(string value)
    {
        StringBuilder result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char ch in value)
        {
            if (ch == '\\') { slashes++; continue; }
            if (ch == '"') result.Append('\\', slashes * 2 + 1);
            else result.Append('\\', slashes);
            result.Append(ch);
            slashes = 0;
        }
        result.Append('\\', slashes * 2);
        return result.Append('"').ToString();
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool check = args.Length == 2 && args[0] == "--check";
        try
        {
            if (args.Length != 0 && !check) throw new ArgumentException();
            string configuration = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "runtime.json");
            var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(configuration));
            if (Convert.ToInt32(data["format"]) != 1) throw new InvalidDataException();
            string repo = Path.GetFullPath((string)data["repo"]);
            string python = Path.Combine(repo, @".venv\Scripts\pythonw.exe");
            string entry = Path.Combine(repo, @"packaging\start_shoko.pyw");
            if (!File.Exists(python) || !File.Exists(entry)) throw new FileNotFoundException();
            string arguments = "-B " + Quote(entry) + " --config " + Quote(configuration);
            if (check) arguments += " --check " + Quote(Path.GetFullPath(args[1]));
            ProcessStartInfo info = new ProcessStartInfo(python, arguments);
            info.WorkingDirectory = repo;
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            using (Process child = Process.Start(info))
            {
                if (check) { child.WaitForExit(); return child.ExitCode; }
            }
            return 0;
        }
        catch (Exception error)
        {
            if (check)
                File.WriteAllText(args[1], "{\"ready\":false,\"error\":\"" + error.GetType().Name + "\"}");
            else MessageBox.Show("No pude abrir Shoko. Comprueba la instalación o vuelve a preparar su acceso.",
                                 "Shoko", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
