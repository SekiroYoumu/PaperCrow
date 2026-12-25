// WebView2 worker for a single, explicitly requested library article.
// A normal browser profile owned by PaperCrow. No debugging port or cookie export.
using System;
using System.Collections.Generic;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

class WebReader : Form {
    readonly WebView2 web = new WebView2();
    readonly JavaScriptSerializer json = new JavaScriptSerializer();
    readonly List<CoreWebView2Frame> frames = new List<CoreWebView2Frame>();
    readonly Timer clock = new Timer { Interval = 850 };
    readonly DateTime start = DateTime.UtcNow;
    DateTime navigation = DateTime.UtcNow;
    string doi, profile, fallback, resolver, domains;
    bool busy, stopped, capturing, openedArticle, followedPDF, login;
    int moves;

    [STAThread]
    public static void Main(string[] args) {
        if (args.Length != 5) return;
        Application.EnableVisualStyles();
        var window = new WebReader {doi=args[0], profile=args[1], resolver=args[2],
                                    fallback=args[3], domains=args[4]};
        window.Start();
        Application.Run();
    }
    void Status(string state) {
        File.WriteAllText("state.tmp",state);
        if (File.Exists("state")) File.Replace("state.tmp","state",null);
        else File.Move("state.tmp","state");
    }
    void Done(string state) {
        if (stopped) return;
        stopped = true;
        clock.Stop();
        Status(state);
        Application.ExitThread();
    }
    bool Allowed(string url) {
        Uri uri;
        if (!Uri.TryCreate(url,UriKind.Absolute,out uri) || uri.Scheme!="https" ||
            !uri.IsDefaultPort || uri.UserInfo.Length!=0) return false;
        foreach (var host in domains.Split(',')) {
            if (uri.Host==host || uri.Host.EndsWith("."+host,StringComparison.OrdinalIgnoreCase)) return true;
        }
        return false;
    }
    void Go(string url) {
        if (!Allowed(url)) { Done("publisher_not_configured"); return; }
        web.CoreWebView2.Navigate(url);
    }
    async void Start() {
        try {
            Width=1120; Height=800; Text="PaperCrow";
            Controls.Add(web);
            web.Dock=DockStyle.Fill;
            var hwnd=Handle;
            web.CreateControl();
            FormClosing += (s,e) => { if (!stopped) Done("login_cancelled"); };
            var env=await CoreWebView2Environment.CreateAsync(null,profile);
            await web.EnsureCoreWebView2Async(env);
            var core=web.CoreWebView2;
            core.Settings.AreDefaultScriptDialogsEnabled=false;
            core.Settings.AreDevToolsEnabled=false;
            core.Settings.IsWebMessageEnabled=false;
            core.PermissionRequested+=(s,e)=>{e.State=CoreWebView2PermissionState.Deny;};
            core.LaunchingExternalUriScheme+=(s,e)=>{e.Cancel=true;};
            core.FrameCreated+=(s,e)=>{
                var f=e.Frame;
                frames.Add(f);
                f.Destroyed+=(a,b)=>frames.Remove(f);
            };
            core.NavigationStarting+=(s,e)=>{
                if (!Allowed(e.Uri) || ++moves>32) {
                    e.Cancel=true;
                    Done("publisher_not_configured");
                    return;
                }
                Text="PaperCrow  |  "+new Uri(e.Uri).Host;
                navigation=DateTime.UtcNow;
            };
            core.NewWindowRequested+=(s,e)=>{
                e.Handled=true;
                if (Allowed(e.Uri)) BeginInvoke(new Action(()=>Go(e.Uri)));
            };
            core.WebResourceResponseReceived+=Response;
            core.DownloadStarting+=Download;
            clock.Tick+=Tick;
            clock.Start();
            Status("resolving");
            Go(resolver);
        } catch { Done("webview_unavailable"); }
    }
    void Download(object sender,CoreWebView2DownloadStartingEventArgs e) {
        var op=e.DownloadOperation;
        e.Handled=true;
        if (!Allowed(op.Uri) || capturing || !openedArticle ||
           (op.MimeType!="application/pdf" && op.MimeType!="application/octet-stream")) {
            e.Cancel=true; return;
        }
        capturing=true;
        e.ResultFilePath=Path.GetFullPath("download.tmp");
        op.BytesReceivedChanged+=(s,t)=>{ if(op.BytesReceived>120000000) op.Cancel(); };
        op.StateChanged+=(s,t)=>{
            if(op.State==CoreWebView2DownloadState.Completed) {
                try { File.Move("download.tmp","article.pdf"); Done("received"); }
                catch { Done("download_failed"); }
            } else if (op.State==CoreWebView2DownloadState.Interrupted) Done("download_failed");
        };
    }
    async void Response(object sender,CoreWebView2WebResourceResponseReceivedEventArgs e) {
        if (stopped || capturing || !openedArticle || !Allowed(e.Request.Uri)) return;
        var response=e.Response;
        try {
            if (response.StatusCode!=200 || !response.Headers.Contains("Content-Type") ||
                !response.Headers.GetHeader("Content-Type").StartsWith("application/pdf",StringComparison.OrdinalIgnoreCase) ||
                (response.Headers.Contains("Content-Disposition") &&
                 response.Headers.GetHeader("Content-Disposition").StartsWith("attachment",StringComparison.OrdinalIgnoreCase))) return;
            if(!followedPDF && !e.Request.Uri.Equals(web.CoreWebView2.Source)) return;
            capturing=true;
            using (var stream=await response.GetContentAsync()) {
                if (stream==null) { capturing=false; return; }
                using(var file=new FileStream("article.tmp",FileMode.Create,FileAccess.Write)) {
                    byte[] bytes=new byte[65536];
                    int n;
                    while ((n=await stream.ReadAsync(bytes,0,bytes.Length))>0) {
                        if (file.Length+n>120000000) { Done("unsafe_download"); return; }
                        file.Write(bytes,0,n);
                    }
                }
            }
            using(var f=File.OpenRead("article.tmp")) {
                var magic=new byte[5];
                if (f.Read(magic,0,5)!=5 || System.Text.Encoding.ASCII.GetString(magic)!="%PDF-") {
                    capturing=false;
                    return;
                }
            }
            File.Move("article.tmp","article.pdf");
            Done("received");
        } catch { capturing=false; }
    }
    // Read just the publisher link or a fixed state from the rendered resolver.
    const string SelectLink=@"(() => {
        if (!/^https:$/.test(location.protocol)) return '';
        const links=Array.from(document.links);
        const a=links.find(x=>/\/uresolver\.do|\/action\/resolve|operation=resolveService/i.test(x.href)
                             && !/abstract|目录|摘要/i.test(x.innerText));
        return a ? a.href : '';
    })()";
    const string Inspect=@"(() => {
        const query=s=>document.querySelector(s);
        const meta=n=>query('meta[name='+CSS.escape(n)+' i]')?.content;
        const expected=EXPECTED;
        const found=meta('citation_doi')||meta('dc.identifier');
        if (found && /^10\./.test(found) && found.trim().toLowerCase()!==expected) return 'mismatch';
        if (query('input[type=password]') || /^(auth|id|login|idp)\./i.test(location.hostname))
            return 'login';
        if (/just a moment|security verification|verify you are human|captcha|人机验证/i.test(document.title))
            return 'verify';
        const anchor=Array.from(document.links).find(a=>
            /article-pdf\/|\/doi\/(epdf|pdf|pdfdirect)\/|\/content\/pdf\/|\/pdfft|\.pdf(?:$|\?)/i.test(a.href)
            && !/supporting|supplement|_si_|suppl|references/i.test(a.href+' '+a.innerText));
        const pdf=meta('citation_pdf_url') || anchor?.href;
        if (!pdf) return '';
        if (!found && !document.body?.innerText.toLowerCase().includes(expected) &&
            !decodeURIComponent(location.href).toLowerCase().includes(expected)) return '';
        return new URL(pdf,document.baseURI).href;
    })()";
    async Task<string> Script(string script, CoreWebView2Frame frame=null) {
        try {
            var raw=frame==null ? await web.CoreWebView2.ExecuteScriptAsync(script)
                                : await frame.ExecuteScriptAsync(script);
            return json.Deserialize<string>(raw) ?? "";
        } catch { return ""; }
    }
    async void Tick(object sender, EventArgs e) {
        double age=(DateTime.UtcNow-start).TotalSeconds;
        if (age>(login?360:85)) { Done(login?"login_timeout":"library_timeout"); return; }
        if (busy || stopped || capturing) return;
        busy=true;
        try {
            double elapsed=(DateTime.UtcNow-navigation).TotalSeconds;
            if (!openedArticle) {
                var url=await Script(SelectLink);
                if (url=="") foreach(var f in frames.ToArray()) {
                    url=await Script(SelectLink,f);
                    if (url!="") break;
                }
                if (url!="" && Allowed(url)) {
                    openedArticle=true;
                    Status("following_resolver");
                    Go(url);
                    return;
                }
                if (age>14 && !login) {
                    openedArticle=true;
                    Status("publisher_lookup");
                    Go(fallback);
                    return;
                }
            }
            var result=await Script(Inspect.Replace("EXPECTED",json.Serialize(doi)));
            if (result=="mismatch") { Done("doi_mismatch"); return; }
            if (result=="login" || (result=="verify" && elapsed>12)) {
                if(!login) {
                    login=true;
                    Text="PaperCrow  |  "+new Uri(web.CoreWebView2.Source).Host;
                    Status("login_required");
                    Show(); Activate();
                }
                return;
            }
            if (!followedPDF && Allowed(result)) {
                followedPDF=true;
                openedArticle=true;
                Status("fetching_pdf");
                if (new Uri(result).GetLeftPart(UriPartial.Authority)==new Uri(web.CoreWebView2.Source).GetLeftPart(UriPartial.Authority)) {
                    // Download via the normal same-origin link. Navigating to an inline
                    // PDF can instead yield Chromium's HTML viewer shell.
                    await Script("(() => { const a=document.createElement('a'); a.href="+json.Serialize(result)+
                        "; a.download='article.pdf'; a.click(); return 'requested'; })()");
                } else Go(result);
                return;
            }
            if (openedArticle && !login && elapsed>23) Done("no_library_pdf");
        } catch { Done("library_navigation_failed"); }
        finally { busy=false; }
    }
}
