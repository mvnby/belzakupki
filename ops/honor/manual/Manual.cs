using System;
using System.IO;
using System.Text;
using System.Drawing;
using System.Diagnostics;
using System.Linq;
using System.Security.Cryptography;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.WinForms;

class Listing {
    public string title {get;set;}
    public string url {get;set;}
    public string deadline {get;set;}
    public string customer_name {get;set;}
    public string status {get;set;}
}
class Page {
    public string source {get;set;}
    public Listing[] rows {get;set;}
    public string error {get;set;}
}
class Result {
    public int received {get;set;}
    public int added {get;set;}
    public int existing {get;set;}
    public int skipped {get;set;}
}

class Manual : Form {
    static readonly string Home = AppDomain.CurrentDomain.BaseDirectory;
    static readonly string[] Sites = {"goszakupki.by", "icetrade.by"};
    readonly WebView2 web = new WebView2 {Dock = DockStyle.Fill};
    readonly Label info = new Label {Dock = DockStyle.Bottom, Height = 56, TextAlign = ContentAlignment.MiddleLeft};
    readonly Button read = new Button {Text = "Забрать тендеры с этой страницы", Dock = DockStyle.Bottom,
        Height = 57, Enabled = false, BackColor = Color.Teal, ForeColor = Color.White, FlatStyle = FlatStyle.Flat};
    readonly ComboBox site = new ComboBox {DropDownStyle = ComboBoxStyle.DropDownList, Width = 152};
    readonly ComboBox term = new ComboBox {Width = 190};
    readonly Button open = new Button {Text = "Искать", AutoSize = true, Enabled = false};
    readonly JavaScriptSerializer json = new JavaScriptSerializer {MaxJsonLength=262144};
    int revision;

    static string Address(int index, string text) {
        string encoded = Uri.EscapeDataString(text);
        var kinds=new[]{"Trade","eTrade","Request","singleSource","Auction","Other","Limited",
            "twoStageFirst","twoStageSecond","Marketing","MarketingForPrice","contractingTrades","socialOrder","negotiations"};
        var filters=String.Join("",kinds.Select(k=>"&t%5B"+k+"%5D=1"));
        return index == 0 ? "https://goszakupki.by/tenders/posted?TendersSearch%5Bregion%5D%5B%5D=2&TendersSearch%5Btext%5D="+encoded :
            "https://icetrade.by/search/auctions?search=%D0%9D%D0%B0%D0%B9%D1%82%D0%B8&zakup_type%5B1%5D=1&zakup_type%5B2%5D=1"+filters+"&r%5B2%5D=2&sort=num%3Adesc&onPage=20&search_text="+encoded;
    }
    static bool Allowed(string address) {
        Uri u;
        return Uri.TryCreate(address,UriKind.Absolute,out u) && u.Scheme=="https" && u.IsDefaultPort &&
            u.UserInfo=="" && Sites.Contains(u.Host);
    }
    static bool IsList(string url) {
        if(!Allowed(url))return false;
        var u=new Uri(url);
        return u.AbsolutePath.TrimEnd('/')==(u.Host==Sites[0]?"/tenders/posted":"/search/auctions");
    }
    public Manual(bool smoke) {
        Text = "BelZakupki   /   Витебская область";
        Font = new Font("Segoe UI", 11);
        WindowState = FormWindowState.Maximized;
        var tools = new FlowLayoutPanel {Dock=DockStyle.Top, AutoSize=true, Padding=new Padding(5)};
        site.Items.AddRange(new object[]{"Госзакупки","IceTrade"});
        term.Items.AddRange(new object[]{"кондиционер","кондиционирование","сплит-система","кондиционеров","сплит система","мультисплит","VRF","VRV"});
        site.SelectedIndex = term.SelectedIndex = 0;
        tools.Controls.AddRange(new Control[]{site,term,open});
        Controls.AddRange(new Control[]{web,tools,read,info});
        info.Text="Выберите площадку и запрос. Проверьте регион в выдаче.";
        web.CreationProperties = new CoreWebView2CreationProperties {UserDataFolder=Path.Combine(Home,"PublicProfile")};
        Shown += async delegate {
            try {
                await web.EnsureCoreWebView2Async(null);
                var core=web.CoreWebView2;
                core.Settings.IsWebMessageEnabled=false;
                core.Settings.AreHostObjectsAllowed=false;
                core.Settings.IsPasswordAutosaveEnabled=false;
                core.Settings.IsGeneralAutofillEnabled=false;
                core.Settings.AreDevToolsEnabled=false;
                core.NewWindowRequested += (s,e)=>{e.Handled=true;};
                core.DownloadStarting += (s,e)=>{e.Cancel=true;};
                core.PermissionRequested += (s,e)=>{e.State=Microsoft.Web.WebView2.Core.CoreWebView2PermissionState.Deny;};
                core.NavigationStarting += (s,e)=>{
                    revision++;
                    read.Enabled=false;
                    if(!Allowed(e.Uri)){e.Cancel=true;info.Text="Переход за пределы площадки остановлен.";}
                };
                core.NavigationCompleted += (s,e)=>{read.Enabled=e.IsSuccess && Allowed(core.Source);};
                if(smoke){ Close(); return; }
                open.Enabled=true;
            } catch { if(smoke){ Environment.Exit(3); return; } info.Text="Не удалось запустить Edge WebView2. Закройте окно и откройте снова."; }
        };
        open.Click += delegate {
            if(term.Text.Trim().Length<2 || term.Text.Length>120) return;
            info.Text="Проверьте результаты и регион. Проверку доступа проходите самостоятельно.";
            web.CoreWebView2.Navigate(Address(site.SelectedIndex,term.Text.Trim()));
        };
        read.Click += async delegate {
            read.Enabled=open.Enabled=false;
            try {
                var generation=revision;
                var url=web.CoreWebView2.Source;
                if(!IsList(url)){info.Text="Откройте список закупок.";return;}
                var js=File.ReadAllText(Path.Combine(Home,"read-page.js"), Encoding.UTF8);
                var page=json.Deserialize<Page>(await web.ExecuteScriptAsync(js));
                if(generation!=revision || web.CoreWebView2.Source!=url) {info.Text="Страница сменилась. Повторите выбор.";return;}
                if(page==null || page.rows==null || page.rows.Length==0 || page.rows.Length>100){
                    info.Text=page==null ? "Нет данных." : page.error;return;
                }
                var source = new Uri(url).Host==Sites[0] ? "goszakupki_by" : "icetrade_by";
                if(page.source!=source) return;
                var rows=Choose(page.rows);
                if(rows.Length==0)return;
                info.Text="Передача выбранных строк…";
                var result=await Task.Run(()=>Send(source,rows,false));
                info.Text=String.Format("Добавлено в базу закупок {0}. Уже было {1}. Пропущено {2}. Проверьте фильтры Manager и раздел «На проверку».",result.added,result.existing,result.skipped);
            } catch {info.Text="Импорт не подтверждён. Проверьте сеть и повторите. Дубли не создаются.";}
            finally {open.Enabled=true;read.Enabled=Allowed(web.CoreWebView2.Source);}
        };
    }

    Listing[] Choose(Listing[] rows) {
        using(var dialog=new Form {Text="Выберите открытые закупки Витебской области", Font=Font,WindowState=FormWindowState.Maximized}) {
            var grid=new DataGridView {Dock=DockStyle.Fill,AllowUserToAddRows=false,AllowUserToDeleteRows=false,
                AutoSizeRowsMode=DataGridViewAutoSizeRowsMode.AllCells,RowHeadersVisible=false,AutoSizeColumnsMode=DataGridViewAutoSizeColumnsMode.Fill};
            grid.DefaultCellStyle.WrapMode=DataGridViewTriState.True;
            grid.DefaultCellStyle.Padding=new Padding(4,9,4,9);
            grid.Columns.Add(new DataGridViewCheckBoxColumn {HeaderText="✓",Width=50,AutoSizeMode=DataGridViewAutoSizeColumnMode.None});
            grid.Columns.Add("notice","Закупка и заказчик");
            grid.Columns.Add("date","Срок и статус");
            grid.Columns[1].FillWeight=72;grid.Columns[2].FillWeight=28;
            foreach(DataGridViewColumn col in grid.Columns) {col.SortMode=DataGridViewColumnSortMode.NotSortable;col.ReadOnly=col.Index!=0;}
            foreach(var r in rows) grid.Rows.Add(false,r.title+"\n"+r.customer_name+"\n"+r.url,r.deadline+"\n"+r.status);
            var ok=new Button {Text="Подтверждаю Витебскую область · Передать в Manager",Height=66,Dock=DockStyle.Bottom};
            var cancel=new Button {Text="Назад",Height=46,Dock=DockStyle.Bottom,DialogResult=DialogResult.Cancel};
            Listing[] selected=new Listing[0];
            ok.Click+=delegate {
                grid.EndEdit();
                selected=rows.Where((r,i)=>object.Equals(grid.Rows[i].Cells[0].Value,true)).ToArray();
                if(selected.Length>0) dialog.DialogResult=DialogResult.OK;
                else MessageBox.Show("Отметьте нужные строки.");
            };
            dialog.Controls.AddRange(new Control[]{grid,ok,cancel});
            return dialog.ShowDialog(this)==DialogResult.OK ? selected : new Listing[0];
        }
    }

    static Result Send(string source, Listing[] rows, bool preview) {
        var serial=new JavaScriptSerializer();
        var body=serial.Serialize(new {source,rows,preview,vitebsk_confirmed=true});
        var key=Encoding.ASCII.GetString(ProtectedData.Unprotect(File.ReadAllBytes(Path.Combine(Home,"device.bin")),null,DataProtectionScope.CurrentUser));
        if(!System.Text.RegularExpressions.Regex.IsMatch(key,"^[0-9a-f]{64}$"))throw new InvalidDataException();
        var start=new ProcessStartInfo(Path.Combine(Environment.SystemDirectory,"curl.exe"),
            "-q --silent --fail --noproxy * --max-time 25 --resolve maxikor.fun:443:193.47.42.213 --config - https://maxikor.fun/api/v1/manual-page"){
            UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardOutput=true
        };
        using(var child=Process.Start(start)) {
            var config="header = \"Authorization: Bearer "+key+"\"\nheader = \"Content-Type: application/json\"\ndata-binary = \""+
                body.Replace("\\","\\\\").Replace("\"","\\\"").Replace("\r","\\r").Replace("\n","\\n")+"\"\n";
            var bytes=Encoding.UTF8.GetBytes(config);
            child.StandardInput.BaseStream.Write(bytes,0,bytes.Length);
            child.StandardInput.Close();
            var output=child.StandardOutput.ReadToEnd();
            child.WaitForExit();
            if(child.ExitCode!=0) throw new IOException();
            var result=serial.Deserialize<Result>(output);
            if(result.received!=rows.Length)throw new InvalidDataException();
            return result;
        }
    }

    [STAThread]
    static int Main(string[] args) {
        if(args.Length==2 && args[0]=="--preview") {
            try {
                var page=new JavaScriptSerializer().Deserialize<Page>(File.ReadAllText(args[1]));
                var result=Send(page.source,page.rows,true);
                return result.existing+result.added==page.rows.Length && result.received>0 ? 0 : 2;
            } catch {return 1;}
        }
        Application.EnableVisualStyles();
        Application.Run(new Manual(args.Length==1 && args[0]=="--smoke"));
        return 0;
    }
}
