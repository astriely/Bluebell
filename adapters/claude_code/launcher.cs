using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

// VS Code launches an executable and passes the bundled Claude binary as argv[1].
static class Launcher
{
    static string Quote(string value)
    {
        return "\"" + Regex.Replace(value, "(\\\\*)(\"|$)", match =>
            match.Groups[1].Value + match.Groups[1].Value
            + (match.Groups[2].Value == "\"" ? "\\\"" : "")) + "\"";
    }

    static async Task Relay(Stream input, Stream output)
    {
        byte[] buffer = new byte[8192];
        int count;
        while ((count = await input.ReadAsync(buffer, 0, buffer.Length)) > 0)
        {
            await output.WriteAsync(buffer, 0, count);
            await output.FlushAsync();
        }
    }

    static int Main(string[] args)
    {
        string root = Path.GetFullPath(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, ".."));
        string adapters = Path.Combine(root, "adapters");
        string arguments = String.Join(" ", new[] { adapters, "claude-vscode" }.Concat(args).Select(Quote));
        var start = new ProcessStartInfo("python.exe", arguments);
        start.UseShellExecute = false;
        start.CreateNoWindow = true;
        start.RedirectStandardInput = true;
        start.RedirectStandardOutput = true;
        start.RedirectStandardError = true;
        using (Process python = Process.Start(start))
        {
            Relay(Console.OpenStandardInput(), python.StandardInput.BaseStream)
                .ContinueWith(task => python.StandardInput.Close());
            Task output = Relay(python.StandardOutput.BaseStream, Console.OpenStandardOutput());
            Task errors = Relay(python.StandardError.BaseStream, Console.OpenStandardError());
            python.WaitForExit();
            Task.WaitAll(output, errors);
            return python.ExitCode;
        }
    }
}
