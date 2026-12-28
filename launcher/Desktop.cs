using System;
using System.Collections.Generic;
using System.Linq;
using System.IO;
using System.Net;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Threading;
using System.Windows.Media;
using System.Web.Script.Serialization;
using System.Threading.Tasks;
using Microsoft.Win32;
using Row = System.Collections.Generic.Dictionary<string,object>;

namespace WhatsAppVaultLauncher {
internal sealed class Desktop {
    internal readonly Window Window;
    readonly string origin, token;
    readonly DispatcherTimer timer = new DispatcherTimer();
    readonly ListBox chats, thread;
    readonly TabControl tabs;
    readonly DateTime epoch = new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc);
    string chat, snapshot;
    Row scope;
    bool changingSelection, polling, loading, older, newer, searching, syncing;
    int generation, ticks;
    List<Entry> people = new List<Entry>();
    public sealed class Entry {
        public Row Data;
        public string Title { get; set; }
        public string Preview { get; set; }
        public string CountLabel { get; set; }
        public string Byline { get; set; }
        public string Body { get; set; }
        public string Before { get; set; }
        public string Match { get; set; }
        public string After { get; set; }
        public string Attachment { get; set; }
        public Visibility HasFile { get; set; }
        public HorizontalAlignment Side { get; set; }
        public string Color { get; set; }
    }
    T Get<T>(string name) where T:class { return (T)Window.FindName(name); }
    Button B(string name) { return Get<Button>(name); }
    TextBox Box(string name) { return Get<TextBox>(name); }
    CheckBox Flag(string name) { return Get<CheckBox>(name); }
    bool Yes(string name) { return Flag(name).IsChecked == true; }
    void Say(string name, string text) { Get<TextBlock>(name).Text = name=="Status" && text!="" ? DateTime.Now.ToString("t")+"    "+text : text; }
    static object Value(Row r,string k) { object v; return r!=null && r.TryGetValue(k,out v) ? v:null; }
    static string S(Row r,string k) { return Convert.ToString(Value(r,k)); }
    static bool On(Row r,string k) { return Convert.ToBoolean(Value(r,k)); }
    static object[] Arr(Row r,string k) { var a=Value(r,k) as System.Collections.IEnumerable; return a==null?new object[0]:a.Cast<object>().ToArray(); }
    string Date(Row r,string k) { return epoch.AddSeconds(Convert.ToDouble(Value(r,k))).ToLocalTime().ToString("g"); }
    bool Confirm(string s) { return MessageBox.Show(Window,s,"WhatsApp Vault",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)==MessageBoxResult.Yes; }
    async Task Run(Func<Task> fn) {
        try { await fn(); }
        catch(Exception ex) { Say("Status",ex.Message); }
    }
    void Click(string name,Func<Task> fn) {
        B(name).Click+=async (s,e)=>{ B(name).IsEnabled=false; await Run(fn); B(name).IsEnabled=true; };
    }
    sealed class LocalClient : WebClient {
        protected override WebRequest GetWebRequest(Uri uri){
            var r=(HttpWebRequest)base.GetWebRequest(uri);
            r.AllowAutoRedirect=false;
            r.Timeout=System.Threading.Timeout.Infinite;
            r.ReadWriteTimeout=System.Threading.Timeout.Infinite;
            return r;
        }
    }
    WebClient Client() {
        var c=new LocalClient { Proxy=null,Encoding=Encoding.UTF8 };
        c.Headers["X-Vault-Token"]=token;
        c.Headers[HttpRequestHeader.ContentType]="application/json";
        return c;
    }
    Task<Row> Api(string route,object data=null) {
        return Task.Run(()=>{
            using(var c=Client()) {
                var json=new JavaScriptSerializer { MaxJsonLength=67108864 };
                try {
                    string url=origin+"/api/"+route;
                    var text=data==null?c.DownloadString(url):c.UploadString(url,json.Serialize(data));
                    return (Row)json.DeserializeObject(text);
                } catch(WebException ex) {
                    if(ex.Response==null) throw;
                    using(var reader=new StreamReader(ex.Response.GetResponseStream()))
                        throw new Exception(S(json.Deserialize<Row>(reader.ReadToEnd()),"error"));
                }
            }
        });
    }
    internal Desktop(string url) {
        var uri=new Uri(url);
        if(uri.Scheme!="http" || uri.Host!="127.0.0.1" || !uri.Query.StartsWith("?token=")) throw new InvalidDataException();
        origin=uri.GetLeftPart(UriPartial.Authority);
        token=uri.Query.Substring(7);
        using(var input=typeof(Desktop).Assembly.GetManifestResourceStream("Vault.xaml"))
            Window=(Window)XamlReader.Load(input);
        tabs=Get<TabControl>("Tabs");
        chats=Get<ListBox>("Chats");
        thread=Get<ListBox>("Thread");
        Window.SourceInitialized+=(s,e)=>{Window.WindowState=WindowState.Maximized;};
        Window.Closing+=(s,e)=>{e.Cancel=true;Window.Hide();};
        Window.Loaded+=async (s,e)=>{
            await Run(LoadChats);
            await AutoSync();
        };
        Box("Filter").TextChanged+=(s,e)=>Filter();
        Get<ComboBox>("Kind").SelectionChanged+=(s,e)=>Filter();
        chats.SelectionChanged+=async(s,e)=>{
            var row=chats.SelectedItem as Entry;
            if(row==null || changingSelection) return;
            chat=S(row.Data,"id");
            await Run(()=>Page("latest"));
        };
        Click("First",()=>Page("first"));
        Click("Latest",()=>Page("latest"));
        Click("Find",Search);
        Box("Query").KeyDown+=async(s,e)=>{if(e.Key==Key.Enter) await Run(Search);};
        Flag("Media").Click+=async(s,e)=>await Run(()=>Page("latest"));
        Get<DatePicker>("Day").SelectedDateChanged+=async(s,e)=>{
            var day=Get<DatePicker>("Day").SelectedDate;
            if(day!=null) await Run(()=>Page("date&from="+(long)(day.Value.ToUniversalTime()-epoch).TotalSeconds));
        };
        thread.AddHandler(ScrollViewer.ScrollChangedEvent,new ScrollChangedEventHandler(Scrolled));
        thread.MouseDoubleClick+=async(s,e)=>{
            var hit=thread.SelectedItem as Entry;
            if(hit==null || !searching) return;
            chat=S(hit.Data,"chat_id");
            changingSelection=true;
            try {
                Box("Filter").Clear();
                Get<ComboBox>("Kind").SelectedIndex=0;
                Filter();
                if(chats.SelectedItem!=null)chats.ScrollIntoView(chats.SelectedItem);
            } finally { changingSelection=false; }
            Flag("Media").IsChecked=false;
            await Run(()=>Page("around&anchor="+S(hit.Data,"id")));
        };
        thread.AddHandler(Button.ClickEvent,new RoutedEventHandler(Attachment));
        ((MenuItem)thread.ContextMenu.Items[0]).Click+=(s,e)=>{
            var row=thread.SelectedItem as Entry;
            if(row!=null) try { Clipboard.SetText(row.Body); } catch(Exception ex) { Say("Status",ex.Message); }
        };
        Click("Export",Export);
        BindBackup();
        BindArchive();
        tabs.SelectionChanged+=async(s,e)=>{
            if(e.Source!=tabs) return;
            Say("Status","");
            if(tabs.SelectedIndex==1) await Run(UsbStatus);
            if(tabs.SelectedIndex==2) {
                if(scope==null) await Run(Archive);
                else await Run(async()=>ShowCoverage(await Api("sync/status")));
            }
        };
        timer.Interval=TimeSpan.FromSeconds(1);
        timer.Tick+=async(s,e)=>{
            if(DateTime.UtcNow>=nextSync) await AutoSync();
            if(polling)return;
            polling=true;
            if((tabs.SelectedIndex==1 && Window.IsVisible) || ticks%8==0) await Run(UsbStatus);
            ++ticks;
            if(tabs.SelectedIndex==2 && ticks%5==0 && Window.IsVisible) await Run(async()=>{
                var state=await Api("enrich/status");
                Say("Enrichment",S(state,"status")+"  "+S(state,"message"));
            });
            polling=false;
        };
        timer.Start();
    }
    static string CountText(object value,string unit) {
        long n=Convert.ToInt64(value);
        return n.ToString("N0")+" "+unit+(n==1?"":"s");
    }
    DateTime nextSync=DateTime.MaxValue;
    bool autoRunning, refreshIncoming;
    int pairing;
    void SyncLabel(string text,bool ok=false){
        Say("AutoStatus",text);
        Get<TextBlock>("AutoStatus").Foreground=ok?Brushes.SeaGreen:Brushes.SaddleBrown;
    }
    async Task AutoSync(){
        if(autoRunning)return;
        autoRunning=true;
        int current=pairing;
        nextSync=DateTime.MaxValue;
        try{
            if(syncing || !B("SyncNow").IsEnabled)return;
            if(scope!=null){
                try{ CheckScope(); }
                catch{ SyncLabel("Auto sync paused · Review privacy"); return; }
            }
            SyncLabel("Checking sync folder…");
            var response=await Api("sync/auto",new {});
            if(current!=pairing)return;
            string state=S(response,"state");
            if(state=="local"){ SyncLabel(""); return; }
            if(state=="busy"){ SyncLabel("Vault busy · Will retry"); return; }
            if(state=="review"){ SyncLabel("Auto sync paused · Review privacy"); return; }
            var report=(Row)response["report"];
            bool conflicts=Convert.ToInt32(response["conflicts"])>0;
            if(state=="checked" && !conflicts)SyncLabel("Folder checked "+DateTime.Now.ToString("t"),true);
            else SyncLabel(state=="index"?"Index delayed · Will retry":state=="pending"?"Transfers pending · Will retry":"Review sync conflicts");
            string summary=String.Format("Automatic sync every five minutes · {0} messages received · {1} sent · {2} bundles pending · {3} messages deferred",report["messages_pulled"],report["messages_pushed"],report["bundles_pending"],report["messages_deferred"]);
            if(scope!=null)Say("SyncInfo",summary);
            refreshIncoming |= Convert.ToInt32(report["bundles_pulled"])>0;
            if(refreshIncoming && !searching && !loading){
                var active=chat;
                int serial=generation;
                await LoadChats(true);
                if(scope!=null && current==pairing){
                    await Archive(true);
                    if(current!=pairing)return;
                    Say("SyncInfo",summary);
                }
                if(searching || loading || serial!=generation || active!=chat)return;
                var view=Scroll(thread);
                if(chat!=null && !newer && view!=null && view.ScrollableHeight-view.VerticalOffset<3)
                    await Page("latest");
                else if(chat!=null)Say("Status","Incoming updates received. Choose Latest to view new messages.");
                refreshIncoming=false;
            }
        }catch(Exception ex){
            if(current==pairing){
                SyncLabel("Sync interrupted · Will retry");
                Say("SyncInfo",ex.Message);
            }
        }finally{
            autoRunning=false;
            nextSync=current==pairing?DateTime.UtcNow.AddMinutes(5):DateTime.UtcNow;
        }
    }
    Task LoadChats(){return LoadChats(false);}
    async Task LoadChats(bool background) {
        var reply=await Api("chats?limit=all");
        if(background && (searching || loading))return;
        people=Arr(reply,"chats").Cast<Row>().Select(r=>new Entry {
            Data=r,Title=S(r,"title"),Preview=S(r,"last_message_preview").Replace("\n"," "),
            CountLabel=String.Format("{0:N0}",r["message_count"])
        }).ToList();
        Get<Border>("PreviousPanel").Visibility=people.Count==0?Visibility.Visible:Visibility.Collapsed;
        Say("Status",CountText(people.Count,"chat")+"     "+CountText(people.Sum(x=>Convert.ToInt64(x.Data["message_count"])),"message")+"     •     Local vault");
        Filter();
        if(chat==null && chats.Items.Count>0) chats.SelectedIndex=0;
        else if(people.Count==0) Say("TitleLine","Choose Backup to import your first chats.");
    }
    void Filter() {
        int kind=Get<ComboBox>("Kind").SelectedIndex;
        var matches=people.Where(p=>(kind==0 || On(p.Data,"is_group")== (kind==2)) &&
            p.Title.IndexOf(Box("Filter").Text,StringComparison.CurrentCultureIgnoreCase)>=0).ToList();
        bool previous=changingSelection;
        changingSelection=true;
        try {
            chats.ItemsSource=matches;
            chats.SelectedItem=matches.FirstOrDefault(p=>S(p.Data,"id")==chat);
        } finally { changingSelection=previous; }
        if(chats.SelectedItem==null || (searching && !previous)){
            ++generation;
            loading=older=newer=searching=false;
            thread.Items.Clear();
            chat=null;
            chats.SelectedItem=null;
            Say("TitleLine",matches.Count==0?"No matching chats. Clear the filter or change the chat type.":"Choose a chat to view messages.");
        }
        B("Export").IsEnabled=chat!=null && !searching;
    }
    Entry Bubble(Row r) {
        bool mine=On(r,"from_me"), file=S(r,"media_sha256")!="";
        string text=S(r,"body"), caption=S(r,"media_caption");
        if(caption!="" && caption!=text) text=(text+"\n"+caption).Trim();
        string before=text!=""?text:S(r,"message_type"), match="", after="";
        if(searching && S(r,"snippet_html")!=""){
            string html=S(r,"snippet_html");
            int start=html.IndexOf("<mark>",StringComparison.Ordinal);
            int end=html.IndexOf("</mark>",StringComparison.Ordinal);
            if(start>=0 && end>=start+6){
                before=WebUtility.HtmlDecode(html.Substring(0,start));
                match=WebUtility.HtmlDecode(html.Substring(start+6,end-start-6));
                after=WebUtility.HtmlDecode(html.Substring(end+7).Replace("<mark>","").Replace("</mark>",""));
            } else before=WebUtility.HtmlDecode(html);
        }
        return new Entry { Data=r, Before=before, Match=match, After=after, Byline=(searching?S(r,"chat_title")+"   •   ":"")+(mine?"You":S(r,"sender_name"))+"    "+Date(r,"timestamp"),
            Body=before+match+after, Attachment=(new[]{"jpg","jpeg","png","gif","bmp","mov","mp4","m4a","wav","mp3"}.Contains(S(r,"media_ext").ToLowerInvariant())?"View ":"Save ")+S(r,"message_type"),
            HasFile=file?Visibility.Visible:Visibility.Collapsed, Color=mine?"#D9F5E7":"White",
            Side=mine?HorizontalAlignment.Right:HorizontalAlignment.Left };
    }
    async Task Search() {
        if(Box("Query").Text.Trim()==""){await Page("latest");return;}
        if(Yes("Only") && chat==null)throw new Exception("Select a chat or clear This chat first.");
        int serial=++generation;
        searching=true; loading=false; B("Export").IsEnabled=false; thread.Items.Clear(); Say("TitleLine","Searching…");
        var data=await Api("search?preview=1&q="+Uri.EscapeDataString(Box("Query").Text)+(Yes("Only")?"&chat_id="+chat:"")+(Yes("Media")?"&media_only=1":""));
        if(serial!=generation)return;
        thread.Items.Clear();
        foreach(Row r in Arr(data,"results")) thread.Items.Add(Bubble(r));
        Say("TitleLine",thread.Items.Count+(On(data,"has_more")?"+":"")+(thread.Items.Count==1?" match":" matches")+(Yes("Only")?" in this chat":" across all chats")+(thread.Items.Count>0?"   ·   Double-click to open":""));
        if(thread.Items.Count>0)thread.ScrollIntoView(thread.Items[0]);
    }
    async void Scrolled(object sender,ScrollChangedEventArgs e) {
        if(loading || searching || e.VerticalChange==0 || thread.Items.Count==0) return;
        if(e.VerticalChange<0 && older && e.VerticalOffset<640) await Run(()=>Page("older"));
        else if(e.VerticalChange>0 && newer && e.ExtentHeight-e.ViewportHeight-e.VerticalOffset<640) await Run(()=>Page("newer"));
    }
    async Task Page(string position) {
        if(chat==null)return;
        bool up=position=="older", down=position=="newer";
        int serial=++generation;
        loading=true; searching=false; B("Export").IsEnabled=true;
        try {
            if(up || down)position+="&anchor="+S(((Entry)thread.Items[up?0:thread.Items.Count-1]).Data,"id");
            else {thread.Items.Clear(); Say("TitleLine","Loading messages…");}
            var result=await Api("chats/"+chat+"/timeline?limit=100&position="+position+(Yes("Media")?"&media_only=1":""));
            if(serial!=generation)return;
            var items=Arr(result,"messages").Cast<Row>().Select(Bubble).ToList();
            if(!down)older=On(result,"has_older");
            if(!up)newer=On(result,"has_newer");
            Say("TitleLine",S((Row)result["chat"],"title")+(items.Count==0 && !up && !down?"   ·   No matching messages":""));
            if(up) {
                var view=Scroll(thread);
                double offset=view.VerticalOffset;
                var first=thread.ItemContainerGenerator.ContainerFromIndex(0) as FrameworkElement;
                double before=first==null?0:first.TranslatePoint(new Point(),thread).Y;
                for(int i=items.Count-1;i>=0;i--)thread.Items.Insert(0,items[i]);
                thread.UpdateLayout();
                var anchor=thread.ItemContainerGenerator.ContainerFromIndex(items.Count) as FrameworkElement;
                if(anchor!=null)view.ScrollToVerticalOffset(view.VerticalOffset+anchor.TranslatePoint(new Point(),thread).Y-before);
                else if(view.VerticalOffset<=offset+1)thread.ScrollIntoView(thread.Items[items.Count]);
            } else {
                foreach(var item in items)thread.Items.Add(item);
                if(!down && items.Count>0){
                    var target=items.FirstOrDefault(x=>position=="around&anchor="+S(x.Data,"id"));
                    thread.ScrollIntoView(target??(position=="latest"?items.Last():items.First()));
                }
            }
            await Dispatcher.Yield(DispatcherPriority.Background);
        } finally {if(serial==generation)loading=false;}
    }
    static ScrollViewer Scroll(DependencyObject p) {
        if(p is ScrollViewer)return (ScrollViewer)p;
        for(int i=0;i<VisualTreeHelper.GetChildrenCount(p);i++){
            var found=Scroll(VisualTreeHelper.GetChild(p,i)); if(found!=null)return found;
        }
        return null;
    }
    async void Attachment(object sender,RoutedEventArgs e) {
        var button=e.OriginalSource as Button;
        var entry=button==null?null:button.DataContext as Entry;
        if(entry==null)return;
        await Run(async()=>{
            string hash=S(entry.Data,"media_sha256"), ext=S(entry.Data,"media_ext").ToLowerInvariant();
            if(!System.Text.RegularExpressions.Regex.IsMatch(hash,"^[0-9a-f]{64}$"))return;
            string path="/media/"+hash;
            if(new[]{"jpg","jpeg","png","gif","bmp"}.Contains(ext) && Convert.ToInt64(Value(entry.Data,"media_size_bytes"))<32000000) {
                var bitmap=await Task.Run(()=>{
                    using(var client=Client())
                    using(var input=new MemoryStream(client.DownloadData(origin+path))) {
                        var image=new System.Windows.Media.Imaging.BitmapImage();
                        image.BeginInit();
                        image.CacheOption=System.Windows.Media.Imaging.BitmapCacheOption.OnLoad;
                        image.DecodePixelWidth=1400;
                        image.StreamSource=input;
                        image.EndInit();
                        image.Freeze();
                        return image;
                    }
                });
                new Window {Owner=Window,Width=760,Height=570,Title=entry.Byline,WindowStartupLocation=WindowStartupLocation.CenterOwner,
                    Content=new Image {Source=bitmap,Stretch=Stretch.Uniform}}.Show();
                return;
            }
            if(new[]{"mov","mp4","m4a","wav","mp3"}.Contains(ext)){
                string root=Environment.GetEnvironmentVariable("WHATSAPP_VAULT_DATA_DIR");
                if(String.IsNullOrWhiteSpace(root))root=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"WhatsAppVault");
                string file=Path.Combine(root,"media",hash.Substring(0,2),hash+"."+ext);
                if(File.Exists(file) && (File.GetAttributes(file)&FileAttributes.ReparsePoint)==0){
                    var player=new MediaElement{LoadedBehavior=MediaState.Manual,UnloadedBehavior=MediaState.Close};
                    var controls=new StackPanel{Orientation=Orientation.Horizontal};
                    var play=new Button{Content="Play"};
                    var pause=new Button{Content="Pause"};
                    var save=new Button{Content="Save a copy"};
                    play.Click+=(a,b)=>player.Play();
                    pause.Click+=(a,b)=>player.Pause();
                    save.Click+=async(a,b)=>await Run(()=>Save(path,"Attachment."+ext));
                    controls.Children.Add(play);controls.Children.Add(pause);controls.Children.Add(save);
                    var content=new DockPanel{Margin=new Thickness(12)};
                    DockPanel.SetDock(controls,Dock.Bottom);
                    content.Children.Add(controls);content.Children.Add(player);
                    var viewer=new Window{Owner=Window,Content=content,Title=entry.Byline,Width=700,Height=480,WindowStartupLocation=WindowStartupLocation.CenterOwner};
                    viewer.Closed+=(a,b)=>player.Close();
                    player.MediaFailed+=(a,b)=>viewer.Title="Cannot play this format. Save a copy to use a different player.";
                    viewer.Show();
                    player.Source=new Uri(file);
                    player.Play();
                    return;
                }
            }
            if(!new[]{"jpg","jpeg","png","gif","bmp","webp","mp4","mov","mp3","opus","ogg","wav","m4a","pdf","docx","xlsx","pptx","txt","zip","heic"}.Contains(ext))ext="bin";
            await Save(path,"Attachment."+ext);
        });
    }
    async Task Save(string path,string name) {
        var picker=new SaveFileDialog {FileName=name,OverwritePrompt=true};
        if(picker.ShowDialog(Window)!=true)return;
        using(var client=Client())await client.DownloadFileTaskAsync(new Uri(origin+path),picker.FileName);
        Say("Status","Saved "+picker.FileName);
    }
    async Task Export() {
        if(chat==null || searching)throw new Exception("Open a conversation first.");
        var picker=new SaveFileDialog {Filter="Chat with media (*.zip)|*.zip|Messages (*.csv)|*.csv|JSON (*.json)|*.json",FileName="Chat",AddExtension=true};
        if(picker.ShowDialog(Window)!=true)return;
        string fmt=new[]{"zip","csv","json"}[picker.FilterIndex-1];
        using(var client=Client())await client.DownloadFileTaskAsync(new Uri(origin+"/api/export/"+fmt+"?chat_id="+chat),picker.FileName);
        Say("Status","Saved "+picker.FileName);
    }
    string savedPhone, lastJob;
    string Device() {
        var item=Get<ComboBox>("Phones").SelectedItem as ComboBoxItem;
        if(item==null) throw new Exception("Detect and choose your iPhone first.");
        return (string)item.Tag;
    }
    string Password() {return Get<PasswordBox>("Password").Password;}
    async Task Start(bool media) {
        string id=Device();
        bool saved=id==savedPhone && Password()=="";
        if(scope!=null)CheckScope();
        if(!Confirm("Back up all chats"+(media?" with available media":"")+"? Saved sync and privacy settings apply."))return;
        await Api("usb/start",new {udid=id,password=saved?null:Password(),use_saved=saved,incremental=Yes("Incremental"),include_media=media});
        Get<PasswordBox>("Password").Clear();
        await UsbStatus();
    }
    void BindBackup() {
        Click("Previous",async()=>{
            if(!Confirm("Copy all saved chats, messages and available original files from the previous Windows Vault on this PC?\n\nThis works only in an empty local beta. The old vault and backups stay in place. No cloud upload or phone connection will start."))return;
            Say("PreviousInfo","Copying and verifying originals. Large vaults can take several minutes. Leave Vault open.");
            try{
                var result=await Api("import/previous-vault",new {confirm=true});
                await Imported();
                Say("Status",CountText(result["messages"],"message")+" and "+CountText(result["media"],"original")+" copied locally. Choose Storage to set up sync.");
            }finally{Say("PreviousInfo","");}
        });
        Click("Detect",async()=>{
            var devices=Get<ComboBox>("Phones");
            devices.Items.Clear();
            var reply=await Api("usb/devices");
            foreach(Row r in Arr(reply,"devices")){
                string id=S(r,"udid");
                if(id.Length<8 || !new[]{"","USB"}.Contains(S(r,"connection_type").ToUpperInvariant()))continue;
                devices.Items.Add(new ComboBoxItem {Tag=id,Content=S(r,"name")+"   iPhone   …"+id.Substring(id.Length-8)});
            }
            if(devices.Items.Count==1)devices.SelectedIndex=0;
            Say("Status",devices.Items.Count==0?"No iPhone detected. Unlock the phone and check Apple Devices.":"Select the iPhone to back up.");
        });
        Click("Quick",()=>Start(false));
        Click("Full",()=>Start(true));
        Click("Cancel",async()=>{if(Confirm("Cancel this transfer?"))await Api("usb/cancel",new {});});
        Click("Remember",async()=>{
            var phone=Device();
            bool reuse=phone==savedPhone && Password()=="";
            if(!Confirm("Save this iPhone in Windows Credential Manager and run Quick Backup for all chats whenever it connects, including now? Your saved sync settings apply."))return;
            await Api("usb/automation",new {action=reuse?"update":"save",udid=phone,password=Password(),enabled=true,include_media=false});
            Get<PasswordBox>("Password").Clear();
            await UsbStatus();
        });
        Click("Pause",async()=>{await Api("usb/automation",new {action="update",udid=savedPhone,enabled=false,include_media=false});await UsbStatus();});
        Click("Forget",async()=>{if(Confirm("Stop automatic backups and forget the saved iPhone password?"))await Api("usb/automation",new {action="forget"});await UsbStatus();});
        Click("Staged",async()=>{
            var sources=Get<ComboBox>("Sources");
            sources.Items.Clear();
            Say("Status","Checking local backups…");
            foreach(Row r in Arr(await Api("usb/staged"),"staged")){

                sources.Items.Add(new ComboBoxItem { Tag=r,Content=S(r,"device_name")+"   "+Date(r,"updated_at")+"   "+S(r,"file_count")+" files"+(On(r,"pick_chats")?"   Pick chats":"")+(On(r,"quick")?"   Messages only":"") });
            }
            Say("Status",sources.Items.Count+" local backups found");
        });
        BindPicker();
        Click("Import",async()=>{
            var item=Get<ComboBox>("Sources").SelectedItem as ComboBoxItem;
            if(item==null)throw new Exception("Choose a local backup first.");
            if(On((Row)item.Tag,"pick_chats"))throw new Exception("Preview this backup and select the chats to import.");
            var selected=(Row)item.Tag;
            var filter=await ConfirmMerge(selected,"All available chats and attachments");
            if(filter==null)return;
            Say("Status","Importing saved backup…");
            var body=new {path=S(selected,"path"),password=Password(),kind="itunes_backup",expected_filter=filter};
            await Api(On(selected,"external")?"import/local-path":"usb/import-staged",body);
            await Imported();
        });
        Click("Local",()=>{
            string folder=Choose();
            if(folder!=null) SelectFolder(folder);
            return Task.FromResult(0);
        });
    }
    void SelectFolder(string folder){
        var sources=Get<ComboBox>("Sources");
        sources.SelectedIndex=-1;
        if(!File.Exists(Path.Combine(folder,"Manifest.db")) || !File.Exists(Path.Combine(folder,"Manifest.plist")))
            throw new Exception("No iPhone backup found in "+folder+". Choose the folder containing Manifest.db and Manifest.plist. Nothing imported.");
        var item=new ComboBoxItem{Content=folder,Tag=new Row{{"path",folder},{"external",true}}};
        sources.Items.Add(item);
        sources.SelectedItem=item;
        Say("Status","Backup files found. Preview to verify the contents. Nothing imported.");
    }
    async Task<Row> ConfirmMerge(Row source,string action){
        if(scope!=null)CheckScope();
        var state=await Api("sync/status");
        var filter=(Row)state["sync_filter"];
        var cloud=(Row)state["cloud_sync"];
        if(On(filter,"needs_review"))throw new Exception("Review your privacy settings in Storage first.");
        var item=Get<ComboBox>("Sources").SelectedItem as ComboBoxItem;
        if(item==null || item.Tag!=source)throw new Exception("The selected backup changed. Please preview again.");
        string scopeText=S(filter,"mode")=="all"?"All current and future chats":"Saved chat selection and name patterns ("+Arr(filter,"effective_chat_ids").Length+" chats currently included)";
        string shared=On(cloud,"configured")?"Sync will share eligible messages and saved originals with\n"+S(cloud,"sync_folder")+"\nIt may also receive chats from other PCs.":"Local only. Cloud sync is off.";
        string location=Environment.GetEnvironmentVariable("WHATSAPP_VAULT_DATA_DIR");
        if(!Confirm(action+"\n\nFrom\n"+S(source,"path")+"\n\nMerge into\n"+location+"\nExisting chats and originals are retained.\n\n"+scopeText+"\nLocal AI index updates "+(On((Row)state["ai_archive"],"enabled")?"on":"off")+".\n"+shared+"\n\nContinue?"))return null;
        return filter;
    }
    void BindPicker(){
        var choices=Get<ListBox>("Choices");
        var sources=Get<ComboBox>("Sources");
        var originals=Get<ComboBox>("Originals");
        var panel=Get<StackPanel>("Picker");
        Row source=null;
        sources.SelectionChanged+=(s,e)=>{source=null;panel.Visibility=Visibility.Collapsed;};
        Click("Pick",async()=>{
            string phone=Device();
            if(!Confirm("Prepare a new list of chats by USB? After it completes, choose Find local Vault backups and preview the Pick chats entry."))return;
            await Api("usb/start",new {udid=phone,pick_chats=true,password=Password(),incremental=Yes("Incremental")});
        });
        Click("Preview",async()=>{
            var item=sources.SelectedItem as ComboBoxItem;
            if(item==null)throw new Exception("Choose a saved backup first.");
            var selected=(Row)item.Tag;
            source=null;
            panel.Visibility=Visibility.Collapsed;
            var response=await Api("import/preview-ios",new {path=S(selected,"path"),password=Password()});
            if(item!=sources.SelectedItem)return;
            choices.ItemsSource=Arr(response,"chats").Cast<Row>().Select(r=>new Entry{Title=S(r,"name"),Data=r}).ToList();
            originals.Items.Clear();
            bool staged=On(selected,"pick_chats");
            originals.Visibility=staged?Visibility.Visible:Visibility.Collapsed;
            Say("Instructions",staged?"Choose a saved source using the same password to avoid a second transfer, or explicitly choose USB.":"Attachments will come from this saved backup without USB.");
            Say("Summary","");
            source=selected;
            panel.Visibility=Visibility.Visible;
            panel.BringIntoView();
            if(staged){
                originals.Items.Add(new ComboBoxItem{Content="Second USB transfer (may take a full backup)"});
                var options=await Api("import/media-sources",new {path=S(selected,"path")});
                if(item!=sources.SelectedItem)return;
                foreach(Row r in Arr(options,"sources")) originals.Items.Add(new ComboBoxItem{Tag=r,Content=S(r,"name")+"   "+S(r,"date")+"   "+S(r,"kind")});
                if(originals.Items.Count>1)originals.SelectedIndex=1;
            }
        });
        Click("SelectAll",()=>{choices.SelectAll();return Task.FromResult(0);});
        Click("Clear",()=>{choices.UnselectAll();return Task.FromResult(0);});
        Func<string[]> selection=()=>choices.SelectedItems.Cast<Entry>().Select(c=>S(c.Data,"jid")).ToArray();
        Click("SelectedText",async()=>{
            var ids=selection();
            if(source==null || ids.Length==0)throw new Exception("Choose at least one chat.");
            var filter=await ConfirmMerge(source,"Messages only for "+ids.Length+" selected chats");
            if(filter==null)return;
            var body=new Row{{"path",S(source,"path")},{"selected_chat_jids",ids},{"password",Password()}};
            bool staged=On(source,"pick_chats");
            body["expected_filter"]=filter;
            if(!staged)body["whatsapp_text_only"]=true;
            await Api(staged?"usb/import-staged":"import/local-path",body);
            await Imported();
        });
        Click("Plan",async()=>{
            var ids=selection();
            var kinds=new[]{"photos","videos","audio","documents"}.Where(Yes).ToArray();
            if(source==null || ids.Length==0 || kinds.Length==0)throw new Exception("Choose chats and attachment types.");
            var body=new Row{{"path",S(source,"path")},{"selected_chat_jids",ids},{"backup_password",Password()},{"media_types",kinds}};
            if(On(source,"pick_chats")){
                var item=originals.SelectedItem as ComboBoxItem;
                if(item==null)throw new Exception("Choose a local source or USB.");
                if(item.Tag!=null){
                    var original=(Row)item.Tag;
                    body["originals_path"]=original["path"];
                    body["originals_password"]=On(original,"encrypted")?Password():null;
                }
            }
            panel.IsEnabled=false;
            try{
                Say("Summary","Checking selected files...");
                var plan=await Api("import/media-plan",body);
                bool usb=On(plan,"requires_usb");
                string summary=String.Format("{0:N0} files to import, {1:N0} already saved, {2:N0} unavailable. {3:N0} MB required.",plan["media_files"],plan["already_saved"],plan["unavailable"],Convert.ToDouble(plan["working_bytes"])/1048576);
                Say("Summary",summary);
                if(Convert.ToInt64(plan["media_files"])==0)return;
                var filter=await ConfirmMerge(source,summary+" "+ids.Length+" chats and selected attachments "+(usb?"by USB. A full transfer may be required.":"from disk without USB."));
                if(filter==null)return;
                body["plan_token"]=plan["plan_token"];
                body["expected_filter"]=filter;
                await Api("import/selected-media",body);
                if(!usb)await Imported();
                Say("Summary",usb?"USB transfer started.":"Import complete.");
            }finally{panel.IsEnabled=true;}
        });
    }
    async Task Imported(){
        Get<PasswordBox>("Password").Clear();
        scope=null;
        await LoadChats();
        if(tabs.SelectedIndex==2)await Archive();
        if(chat!=null)await Page("latest");
    }
    async Task UsbStatus(){
        var data=await Api("usb/status");
        var auto=(Row)data["automation"];
        savedPhone=S(auto,"udid");
        Say("AutoLabel",(On(auto,"enabled")?"Automatic Quick Backup on":"Automatic Quick Backup off")+"   "+S(auto,"notice"));
        var state=S(data,"status");
        bool active=state=="running" || state=="importing";
        B("Cancel").IsEnabled=state=="running";
        B("Quick").IsEnabled=B("Full").IsEnabled=!active;
        Say("ProgressLabel",S(data,"message")+"   •   "+S(data,"kept_files")+" saved   ·   "+S(data,"discarded_files")+" skipped");
        var bar=Get<ProgressBar>("Progress");
        bar.Value=Convert.ToDouble(data["percent"]);
        bar.IsIndeterminate=active && bar.Value==0;
        string logs=String.Join(Environment.NewLine,Arr(data,"logs"));
        if(Box("Logs").Text!=logs){Box("Logs").Text=logs;Box("Logs").ScrollToEnd();}
        if(state=="completed" && lastJob!=S(data,"started_at") && !On(data,"pick_chats") && !On(data,"staged_import")){
            lastJob=S(data,"started_at");await Imported();
        }
    }
    string Choose(){
        using(var dialog=new System.Windows.Forms.FolderBrowserDialog())
            return dialog.ShowDialog()==System.Windows.Forms.DialogResult.OK?dialog.SelectedPath:null;
    }
    string When(Row r,string key) { return Value(r,key)==null?"unknown":Date(r,key); }
    void ShowCoverage(Row reply){
        var ai=(Row)reply["ai_archive"];
        var c=(Row)reply["coverage"];
        var cloud=(Row)reply["cloud_sync"];
        int conflicts=Convert.ToInt32(cloud["conflicts"]);
        B("Conflicts").Visibility=conflicts>0?Visibility.Visible:Visibility.Collapsed;
        B("Conflicts").Content=CountText(conflicts,"differing message")+" · Review saved versions";
        string detail=CountText(c["nonempty"],"chat")+" with messages   ·   "+CountText(c["messages"],"message")+"   ·   Latest in selection "+When(c,"cutoff")+(Value(c,"cutoff")==null?"":" local time");
        detail+="\nLast recorded import "+When(c,"imported")+"  "+S(c,"source")+"   ·   Phone coverage unverified";
        detail+="\n"+CountText(c["unlinked"],"attachment message")+" without a file link   ·   "+CountText(c["untranscribed"],"audio message")+" without a transcript";
        detail+="\nAI index (pages use UTC) "+(On(ai,"refresh_interrupted")?"interrupted":When(ai,"last_updated_ts"))+"   ·   "+CountText(ai["messages_indexed"],"message")+" in "+CountText(ai["chats_indexed"],"chat");
        if(S(ai,"messages_indexed")!=S(c,"messages")) detail+="   ·   Check coverage before use";
        if(On(cloud,"configured"))detail+="\nLast local sync pass "+When(cloud,"last_sync_ts")+"   ·   Check your cloud app for upload status.";
        Say("Coverage",detail);
    }
    async Task ReviewConflicts(){
        var content=new StringBuilder("Local versions are unchanged. Incoming alternatives are saved separately. Showing up to 50 recent differences.\n");
        foreach(Row r in Arr(await Api("sync/conflicts"),"conflicts")){
            var alt=(Row)r["incoming"];
            content.Append("\n"+S(r,"title")+"    "+S(r,"external_id")+"\nHere    "+Date(r,"timestamp")+"    "+S(r,"local_body")+"    "+S(r,"local_media"));
            content.Append("\nIncoming    "+Date(alt,"timestamp")+"    "+S(alt,"body")+"    "+S(alt,"media_sha256")+"\n");
        }
        new Window { Owner=Window, Title="Saved differences", Width=700, Height=480, WindowStartupLocation=WindowStartupLocation.CenterOwner,
            Content=new TextBox { Text=content.ToString(), TextWrapping=TextWrapping.Wrap, IsReadOnly=true, VerticalScrollBarVisibility=ScrollBarVisibility.Auto, Padding=new Thickness(16) } }.ShowDialog();
    }
    Task Archive(){return Archive(false);}
    async Task Archive(bool background){
        var original=scope;
        var reply=await Api("sync/status");
        if(background){
            if(original!=scope)return;
            try{ CheckScope(); }catch{return;}
        }
        ShowCoverage(reply);
        scope=(Row)reply["sync_filter"];
        Get<TextBlock>("Shared").Text=S((Row)reply["cloud_sync"],"sync_folder");
        var cloud=(Row)reply["cloud_sync"];
        bool on=On(cloud,"configured");
        Say("Mode",on?(On(cloud,"reachable")?"Local + cloud sync":"Cloud folder offline"):"Local only");
        B("Share").Visibility=on?Visibility.Collapsed:Visibility.Visible;
        B("Unshare").Visibility=B("SyncNow").Visibility=on?Visibility.Visible:Visibility.Collapsed;
        Say("SyncInfo",on?CountText(cloud["unpushed_messages"],"message")+" waiting to send   ·   "+CountText(cloud["pending_remote_bundles"],"incoming bundle")+". Auto sync runs at startup, after imports and every five minutes, including in the tray.":"This beta uses a separate vault on this PC. Your installed vault stays untouched.");
        Flag("Index").IsChecked=On((Row)reply["ai_archive"],"enabled");

        Say("Scope","Saved privacy selection   ·   "+CountText(Arr(scope,"effective_chat_ids").Length,"chat")+" included");
        var list=Get<ListBox>("Selection");
        list.ItemsSource=people;
        list.UnselectAll();
        var ids=new HashSet<object>(Arr(scope,"allowed_chat_ids"));
        foreach(var item in people) if(ids.Contains(item.Data["id"]))list.SelectedItems.Add(item);
        Flag("All").IsChecked=S(scope,"mode")=="all";
        Box("Patterns").Text=String.Join(", ",Arr(scope,"name_patterns"));
    }
    async Task Copy(bool media){
        CheckScope();
        if(syncing)return;
        syncing=true;
        try{
            string count=Arr(scope,"effective_chat_ids").Length.ToString("N0");
            string details="Messages and indexes";
            if(media){
                var size=await Api("ai-archive/estimate",new {expected_filter=scope});
                details=String.Format("Messages and {0:N0} original files ({1:N1} MB)",size["media_files"],Convert.ToDouble(size["media_bytes"])/1048576);
            }
            if(!Confirm(details+" from "+count+" chats in your saved selection will be copied to a separate folder. Continue?"))return;
            B("OpenCopy").IsEnabled=false;
            Say("Result","Building your folder…");
            var report=await Api("ai-archive/folder",new {expected_filter=scope,include_media=media});
            snapshot=S(report,"target_dir");
            Say("Result",snapshot);
            B("OpenCopy").IsEnabled=true;
        }catch{Say("Result","Export stopped. See status below.");throw;}
        finally{syncing=false;}
    }
    async Task ProcessFiles(string kind){
        CheckScope();
        var state=await Api("enrich/status");
        var config=(Row)state["config"];
        await Api("enrich/start",new {expected_filter=scope,kinds=new[]{kind},config=new {
            local_only=true,expected_revision=S(config,"revision"),docs_enabled=true,voice_enabled=true
        }});
        Say("Enrichment","Started offline processing.");
    }
    void CheckScope(){
        if(scope==null || On(scope,"needs_review"))throw new Exception("Review the privacy selection first.");
        var selected=Get<ListBox>("Selection").SelectedItems.Cast<Entry>().Select(item=>item.Data["id"]);
        if(Yes("All")!=(S(scope,"mode")=="all") || Box("Patterns").Text!=String.Join(", ",Arr(scope,"name_patterns")) ||
           !new HashSet<object>(Arr(scope,"allowed_chat_ids")).SetEquals(selected))
            throw new Exception("Save or reload your privacy selection before continuing.");
    }
    async Task Share(bool disconnect){
        CheckScope();
        string folder=disconnect?"":Choose();
        if(folder==null || !Confirm(disconnect?"Disconnect shared sync? Existing copies remain.":"Connect to "+folder+"?\n\nAutomatic two-way sync starts immediately and continues in the tray. This shares "+(S(scope,"mode")=="all"?"all current and future chats":Arr(scope,"effective_chat_ids").Length+" selected chats and future name matches")+" and available originals. All incoming chats may be received. Anyone with folder access can read the data."))return;
        await Api("sync/config",new {expected_filter=scope,sync_folder=folder,storage_v2=true});
        ++pairing;
        SyncLabel("");
        await Archive();
        if(!disconnect)await AutoSync();
    }
    void BindArchive(){
        Click("Reload",Archive);
        Click("Conflicts",ReviewConflicts);
        Click("Share",()=>Share(false));
        Click("Unshare",()=>Share(true));
        Click("SyncNow",async()=>{
            CheckScope();
            if(!Confirm("Sync all chats and media in your saved selection with "+Get<TextBlock>("Shared").Text+"?"))return;
            Say("Status","Syncing...");
            var result=await Api("sync/now",new {expected_filter=scope});
            await LoadChats();
            if(chat!=null)await Page("latest");
            await Archive();
            var report=(Row)result["report"];
            Say("SyncInfo",String.Format("{0} messages received   ·   {1} sent   ·   {2} incoming bundles pending   ·   {3} messages deferred",report["messages_pulled"],report["messages_pushed"],report["bundles_pending"],report["messages_deferred"])); Say("Status",S(result,"ai_archive_warning")!=""?S(result,"ai_archive_warning"):"Local sync pass finished. Check the cloud client for upload status.");
        });
        Flag("Index").Click+=async(s,e)=>await Run(async()=>{
            try{
                CheckScope();
                await Api("sync/config",new {expected_filter=scope,ai_archive_enabled=Yes("Index")});
            }catch{Flag("Index").IsChecked=!Yes("Index");throw;}
        });
        Click("Reindex",async()=>{
            CheckScope();
            if(!Confirm("Refresh the AI indexes on this PC for your saved privacy selection?"))return;
            await Api("ai-archive/rebuild",new {expected_filter=scope,full_rebuild=false});
            ShowCoverage(await Api("sync/status"));
            Say("Status","AI archive updated.");
        });
        Click("OpenIndex",async()=>{
            CheckScope();
            // Reconcile a pending scope change or locked index before exposing a stale view.
            await Api("ai-archive/rebuild",new {expected_filter=scope,full_rebuild=false});
            ShowCoverage(await Api("sync/status"));
            await Api("system/open-folder",new {target="ai_archive"});
        });
        Click("TextCopy",()=>Copy(false));
        Click("MediaCopy",()=>Copy(true));
        Click("OpenCopy",async()=>{await Api("system/open-folder",new {target="ai_snapshot",expected_path=snapshot});});
        Click("SaveScope",async()=>{
            var ids=Get<ListBox>("Selection").SelectedItems.Cast<Entry>().Select(item=>item.Data["id"]).ToArray();
            if(!Confirm((Yes("All")?"Include all current and future chats":"Use "+ids.Length+" selected chats and name patterns")+" for future sync and exports? Existing copies may still contain older files."))return;
            var result=await Api("sync/filter",new {mode=Yes("All")?"all":"selected",allowed_chat_ids=ids,name_patterns=Box("Patterns").Text});
            await Archive();
            Say("Status","Privacy settings saved. "+S(result,"sync_ai_warning"));
        });
        Click("Voice",()=>ProcessFiles("voice"));
        Click("Docs",()=>ProcessFiles("document"));
        Click("StopVoice",async()=>{await Api("enrich/cancel",new {});});
    }
}
}
