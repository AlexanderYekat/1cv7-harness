using System;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

[assembly: AssemblyVersion("1.0.0.0")]
[assembly: ComVisible(false)]

namespace Harness77
{
    [ComVisible(true), Guid("C27E4D1D-E462-416A-93B4-D2EDD504E6C3")]
    [InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
    public interface IViewer
    {
        [DispId(1)] void Open(int parentWindow, string userDataFolder);
        [DispId(2)] string State { get; }
        [DispId(3)] void Send(string message);
        [DispId(4)] string LastMessage { get; }
        [DispId(5)] string Error { get; }
        [DispId(6)] void Resize();
        [DispId(7)] void Close();
    }

    [ComVisible(true), Guid("062E4793-7218-43D5-9F8C-E699F6FE83A1")]
    [ProgId("Harness77.WebView"), ClassInterface(ClassInterfaceType.None), ComDefaultInterface(typeof(IViewer))]
    public sealed class Viewer : IViewer
    {
        private const string PageUrl = "https://harness77.example/page.html";
        private static readonly object LoaderLock = new object();
        private static bool loaderConfigured;
        [StructLayout(LayoutKind.Sequential)]
        private struct Rect { public int Left, Top, Right, Bottom; }

        [DllImport("user32.dll")] private static extern bool GetClientRect(IntPtr window, out Rect rect);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern bool SetWindowText(IntPtr window, string text);
        [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
        [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
        [DllImport("kernel32.dll")] private static extern uint GetCurrentProcessId();

        private IntPtr parent;
        private CoreWebView2Controller controller;
        public string State { get; private set; }
        public string LastMessage { get; private set; }
        public string Error { get; private set; }

        public Viewer()
        {
            State = "new";
            LastMessage = "";
            Error = "";
        }

        public void Open(int parentWindow, string userDataFolder)
        {
            if (State != "new") throw new InvalidOperationException("Open creates one view per object.");
            parent = new IntPtr(parentWindow);
            uint process;
            if (GetWindowThreadProcessId(parent, out process) != GetCurrentThreadId() ||
                process != GetCurrentProcessId() || Thread.CurrentThread.GetApartmentState() != ApartmentState.STA)
                throw new ArgumentException("The parent must belong to the calling UI thread.");
            if (String.IsNullOrEmpty(userDataFolder) || !Path.IsPathRooted(userDataFolder))
                throw new ArgumentException("An absolute WebView2 profile directory is required.");
            State = "opening";
            var previous = SynchronizationContext.Current;
            try
            {
                if (previous == null)
                    SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
                Initialize(userDataFolder);
            }
            finally { SynchronizationContext.SetSynchronizationContext(previous); }
        }

        private async void Initialize(string userDataFolder)
        {
            try
            {
                string directory = Path.GetDirectoryName(typeof(Viewer).Assembly.Location);
                lock (LoaderLock)
                {
                    if (!loaderConfigured)
                    {
                        CoreWebView2Environment.SetLoaderDllFolderPath(directory);
                        loaderConfigured = true;
                    }
                }
                var environment = await CoreWebView2Environment.CreateAsync(null, userDataFolder);
                if (State == "closed") return;
                State = "creating-controller";
                var created = await environment.CreateCoreWebView2ControllerAsync(parent);
                if (State == "closed") { created.Close(); return; }
                controller = created;
                Resize();
                controller.IsVisible = true;
                var page = controller.CoreWebView2;
                page.Settings.AreHostObjectsAllowed = false;
                page.Settings.AreDefaultScriptDialogsEnabled = false;
                page.Settings.AreDevToolsEnabled = false;
                page.NewWindowRequested += (sender, e) => { e.Handled = true; };
                page.SetVirtualHostNameToFolderMapping("harness77.example", Path.Combine(directory, "page"),
                                                       CoreWebView2HostResourceAccessKind.Deny);
                page.NavigationStarting += (sender, e) => { e.Cancel = e.Uri != PageUrl; };
                page.NavigationCompleted += (sender, e) =>
                {
                    if (!e.IsSuccess && State != "closed") { Error = e.WebErrorStatus.ToString(); State = "failed"; }
                };
                page.WebMessageReceived += (sender, e) =>
                {
                    if (e.Source != PageUrl || State == "closed") return;
                    LastMessage = e.TryGetWebMessageAsString();
                    if (State == "loading-page" && LastMessage == "ready") State = "ready";
                    // The dedicated host control exposes the latest message to the form's UI.
                    SetWindowText(parent, LastMessage);
                };
                State = "loading-page";
                page.Navigate(PageUrl);
            }
            catch (Exception e)
            {
                if (State != "closed") { Error = e.Message; State = "failed"; }
                if (controller != null) { controller.Close(); controller = null; }
            }
        }

        public void Resize()
        {
            Rect r;
            if (controller != null && GetClientRect(parent, out r))
                controller.Bounds = Rectangle.FromLTRB(r.Left, r.Top, r.Right, r.Bottom);
        }

        public void Send(string message)
        {
            if (State != "ready") throw new InvalidOperationException("Wait for State = ready.");
            controller.CoreWebView2.PostWebMessageAsString(message);
        }

        public void Close()
        {
            State = "closed";
            if (controller != null) { controller.Close(); controller = null; }
        }
    }
}
