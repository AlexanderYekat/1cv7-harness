using System;
using System.IO;
using System.Windows.Forms;

internal static class CheckHost
{
    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 1) return 2;
        int result = 1;
        using (var form = new Form())
        using (var panel = new Panel())
        using (var poll = new Timer())
        {
            form.ShowInTaskbar = false;
            form.Opacity = 0;
            panel.Dock = DockStyle.Fill;
            form.Controls.Add(panel);
            dynamic view = null;
            const string message = "Документ 42";
            bool sent = false;
            DateTime expires = DateTime.UtcNow.AddSeconds(90);
            form.Shown += (sender, e) =>
            {
                view = Activator.CreateInstance(Type.GetTypeFromProgID("Harness77.WebView", true));
                view.Open(panel.Handle.ToInt32(), Path.GetFullPath(args[0]));
                poll.Start();
            };
            poll.Interval = 100;
            poll.Tick += (sender, e) =>
            {
                string state = view.State;
                if (state == "ready" && !sent) { view.Send(message); sent = true; }
                if ((string)view.LastMessage == "ack:" + message)
                {
                    Console.WriteLine("x86 WebView2: " + view.LastMessage);
                    result = 0;
                }
                else if (state != "failed" && DateTime.UtcNow < expires) return;
                else Console.Error.WriteLine("WebView2 state=" + state + " error=" + (string)view.Error);
                poll.Stop();
                view.Close();
                form.Close();
            };
            Application.Run(form);
        }
        return result;
    }
}
