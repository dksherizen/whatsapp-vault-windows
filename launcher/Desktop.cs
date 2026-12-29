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
internal sealed class Desktop : System.Windows.Forms.IWin32Window {
    IntPtr System.Windows.Forms.IWin32Window.Handle { get { return new System.Windows.Interop.WindowInteropHelper(Window).Handle; } }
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
        public Visibility VoiceSave { get; set; }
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
    readonly HashSet<string> pendingClicks=new HashSet<string>();
    void Click(string name,Func<Task> fn) {
        var button=B(name);
        button.Click+=async (s,e)=>{
            if(!pendingClicks.Add(name))return;
            button.IsEnabled=false;
            UpdateActions();
            try { await Run(fn); }
            finally {
                pendingClicks.Remove(name);
                button.IsEnabled=true;
                UpdateActions();
                FolderControls();
            }
        };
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
                    string detail;
                    using(var reader=new StreamReader(ex.Response.GetResponseStream())){
                        try { detail=S(json.Deserialize<Row>(reader.ReadToEnd()),"error"); }
                        catch(ArgumentException){ throw new IOException("Vault could not read the server response.",ex); }
                        catch(InvalidOperationException){ throw new IOException("Vault returned an unexpected response.",ex); }
                    }
                    throw new IOException(String.IsNullOrEmpty(detail)?ex.Message:detail,ex);
                }
            }
        });
    }
    internal async Task PrepareToQuit(){
        timer.Stop();
        folderTimer.Stop();
        try { await Api("desktop/quit",new {confirm=true}); }
        catch { timer.Start(); folderTimer.Start(); throw; }
    }
    internal Desktop(string url) {
        var uri=new Uri(url);
        if(uri.Scheme!="http" || uri.Host!="127.0.0.1" || !uri.Query.StartsWith("?token=")) throw new InvalidDataException();
        origin=uri.GetLeftPart(UriPartial.Authority);
        token=uri.Query.Substring(7);
        ServicePointManager.FindServicePoint(uri,null).ConnectionLimit=8;
        using(var input=typeof(Desktop).Assembly.GetManifestResourceStream("Vault.xaml"))
            Window=(Window)XamlReader.Load(input);
        tabs=Get<TabControl>("Tabs");
        chats=Get<ListBox>("Chats");
        thread=Get<ListBox>("Thread");
        Window.SourceInitialized+=(s,e)=>{Window.WindowState=WindowState.Maximized;};
        Window.Closing+=(s,e)=>{e.Cancel=true;Window.Hide();};
        Window.IsVisibleChanged+=(s,e)=>{if(!Window.IsVisible)StopNote();};
        B("StopNote").Click+=(s,e)=>StopNote();
        noteTimer.Tick+=(s,e)=>{
            if(noteClock.Elapsed>=noteDuration){StopNote();return;}
            Say("NoteStatus","Playing voice note   ·   "+Duration((int)noteClock.Elapsed.TotalSeconds)+" / "+
                Duration(Math.Ceiling(noteDuration.TotalSeconds))+"   ·   "+noteByline);
        };
        Window.Loaded+=async (s,e)=>{
            await Run(LoadChats);
            await AutoSync();
        };
        Box("Filter").TextChanged+=(s,e)=>Filter();
        Get<ComboBox>("Kind").SelectionChanged+=(s,e)=>Filter();
        chats.SelectionChanged+=async(s,e)=>{
            var row=chats.SelectedItem as Entry;
            if(row==null || changingSelection) return;
            StopNote();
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
            if(tabs.SelectedIndex!=0)StopNote();
            Say("Status","");
            if(tabs.SelectedIndex==1) await Run(UsbStatus);
            if(tabs.SelectedIndex==2) {
                if(scope==null) await Run(Archive);
                else await Run(async()=>{
                    var reply=await Api("sync/status");
                    ShowCoverage(reply);
                    StorageOverview(reply);
                });
            }
        };
        folderTimer.Interval=TimeSpan.FromSeconds(1);
        folderTimer.Tick+=async (s,e)=>await Task.WhenAll(PollFolder(),PollPhone());
        folderTimer.Start();
        timer.Interval=TimeSpan.FromSeconds(1);
        timer.Tick+=async(s,e)=>{
            if(DateTime.UtcNow>=nextSync) await AutoSync();
            if(BackupReminder!=null && ticks%300==0 && !usbBusy)await Run(CheckReminder);
            ++ticks;
            if(tabs.SelectedIndex==2 && ticks%5==0 && Window.IsVisible) await Run(async()=>{
                var state=await Api("enrich/status");
                Say("Enrichment",S(state,"status")+"  "+S(state,"message"));
            });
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
        if(autoRunning || driveWorking || driveOffline)return;
        autoRunning=true;
        int current=pairing;
        nextSync=DateTime.MaxValue;
        try{
            if(syncing || manualSync)return;
            FolderControls();
            if(scope!=null){
                try{ CheckScope(); }
                catch{ SyncLabel("Auto sync paused · Review privacy"); Say("FolderWarning","Save or reload your privacy settings to resume syncing."); return; }
            }
            SyncLabel("Checking sync folder…");
            var response=await Api("sync/auto",new {});
            if(current!=pairing)return;
            string state=S(response,"state");
            if(state=="offline"){ SyncLabel("Sync paused · Reconnect backup drive"); return; }
            if(state=="local"){ SyncLabel(""); return; }
            if(state=="busy"){ SyncLabel("Vault busy · Will retry"); return; }
            if(state=="paused"){ SyncLabel("Uploads paused · See Storage"); return; }
            if(state=="review"){ SyncLabel("Auto sync paused · Review privacy"); Say("FolderWarning","Review and save your privacy settings to resume syncing."); return; }
            var report=(Row)response["report"];
            bool conflicts=Convert.ToInt32(response["conflicts"])>0;
            if(state=="checked" && !conflicts)SyncLabel("Folder checked "+DateTime.Now.ToString("t"),true);
            else SyncLabel(state=="index"?"Index delayed · Will retry":state=="pending"?"Transfers pending · Will retry":"Review sync conflicts");
            if(scope!=null){ShowTransfer(report);Say("FolderWarning","");}
            refreshIncoming |= Convert.ToInt32(report["bundles_pulled"])>0 || Convert.ToInt32(report["messages_pulled"])>0;
            if(refreshIncoming && !searching && !loading){
                var active=chat;
                int serial=generation;
                await LoadChats(true);
                if(scope!=null && current==pairing){
                    await Archive(true);
                    if(current!=pairing)return;
                    ShowTransfer(report);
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
                Say("FolderWarning",ex.Message);
            }
        }finally{
            autoRunning=false;
            FolderControls();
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
        if(S(r,"system_event")!="")text=S(r,"system_event")+"  ·  "+text;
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
        bool note=IsNote(S(r,"media_ext").ToLowerInvariant());
        return new Entry { VoiceSave=note?Visibility.Visible:Visibility.Collapsed, Data=r, Before=before, Match=match, After=after, Byline=(searching?S(r,"chat_title")+"   •   ":"")+(mine?"You":S(r,"sender_name"))+"    "+Date(r,"timestamp"),
            Body=before+match+after, Attachment=note?"▶ Play voice":(new[]{"jpg","jpeg","png","gif","bmp","mov","mp4","m4a","wav","mp3"}.Contains(S(r,"media_ext").ToLowerInvariant())?"View ":"Save ")+S(r,"message_type"),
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
    static bool IsNote(string ext){return ext=="opus" || ext=="ogg" || ext=="oga" || ext=="ptt";}
    readonly DispatcherTimer noteTimer=new DispatcherTimer{Interval=TimeSpan.FromMilliseconds(250)};
    readonly System.Diagnostics.Stopwatch noteClock=new System.Diagnostics.Stopwatch();
    System.Media.SoundPlayer notePlayer;
    TimeSpan noteDuration;
    string noteByline="";
    int noteGeneration;
    void StopNote(){
        ++noteGeneration;
        noteTimer.Stop();
        noteClock.Reset();
        if(notePlayer!=null){
            notePlayer.Stop();
            notePlayer.Dispose();
            notePlayer=null;
        }
        Get<DockPanel>("NowPlaying").Visibility=Visibility.Collapsed;
    }
    async Task PlayNote(string path,string byline){
        StopNote();
        int request=noteGeneration;
        Get<DockPanel>("NowPlaying").Visibility=Visibility.Visible;
        Say("NoteStatus","Opening voice note…");
        try{
            byte[] wav;
            using(var c=Client())wav=await c.DownloadDataTaskAsync(new Uri(origin+path+"?preview=voice"));
            if(request!=noteGeneration)return;
            notePlayer=new System.Media.SoundPlayer(new MemoryStream(wav,false));
            notePlayer.Load();
            // The preview endpoint emits a PCM WAV with a 44-byte header.
            noteDuration=TimeSpan.FromSeconds((wav.Length-44.0)/BitConverter.ToInt32(wav,28));
            noteByline=byline;
            notePlayer.Play();
            noteClock.Restart();
            noteTimer.Start();
            Say("NoteStatus","Playing voice note   ·   "+byline);
        }catch(Exception){
            if(request!=noteGeneration)return;
            StopNote();
            Say("Status","Could not play this voice note. Check audio output or choose Save original. Preview supports up to 30 minutes.");
        }
    }
    async void Attachment(object sender,RoutedEventArgs e) {
        var button=e.OriginalSource as Button;
        var entry=button==null?null:button.DataContext as Entry;
        if(entry==null)return;
        await Run(async()=>{
            string hash=S(entry.Data,"media_sha256"), ext=S(entry.Data,"media_ext").ToLowerInvariant();
            if(!System.Text.RegularExpressions.Regex.IsMatch(hash,"^[0-9a-f]{64}$"))return;
            string path="/media/"+hash;
            if(IsNote(ext)){
                if((string)button.Tag=="save")await Save(path,"Attachment."+ext);
                else await PlayNote(path,entry.Byline);
                return;
            }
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
                if(String.IsNullOrWhiteSpace(root))root=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"WhatsAppVault-Beta2");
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
    internal Action<string> BackupReminder;
    internal void ShowBackup(){tabs.SelectedIndex=1;}
    async Task CheckReminder(){
        var reminder=await Api("usb/backup-reminder",new {});
        Say("LastPhone",Value(reminder,"last_import")==null?"":"Last successful phone import   ·   "+When(reminder,"last_import"));
        if(On(reminder,"due") && BackupReminder!=null)
            BackupReminder(On(reminder,"waiting")?
                "A saved backup is waiting for your password. Finish importing before messages disappear.":
                "Your last phone import was over 24 hours ago. Connect and unlock your iPhone to save disappearing messages.");
    }
    string savedPhone, lastJob;
    string Device() {
        var item=Get<ComboBox>("Phones").SelectedItem as ComboBoxItem;
        if(item==null) throw new Exception("Detect and choose your iPhone first.");
        return (string)item.Tag;
    }
    string Password() {return Get<PasswordBox>("Password").Password;}
    string logSession="", readyPath="", readyPhone="", lastScan="", pendingStart="";
    bool readyEncrypted, credentialsAvailable, automaticEnabled, automaticMedia;
    static string AutoMode(bool media){return media?"Messages + media":"Messages only";}
    bool SavedFor(string id){
        return !String.IsNullOrEmpty(id) && String.Equals(id,savedPhone,StringComparison.OrdinalIgnoreCase);
    }
    void PasswordHint(){
        var item=Get<ComboBox>("Phones").SelectedItem as ComboBoxItem;
        string phone=readyEncrypted?readyPhone:item==null?"":(string)item.Tag;
        bool saved=SavedFor(phone);
        Flag("KeepPassword").Visibility=credentialsAvailable?Visibility.Visible:Visibility.Collapsed;
        Flag("KeepPassword").Content=saved?"Update saved password after import":"Remember password on this PC";
        B("UnlockLater").Visibility=pendingStart!=""?Visibility.Visible:Visibility.Collapsed;
        Say("PasswordHint",readyEncrypted?"Enter your encrypted backup password and press Enter to finish importing.":
            pendingStart!=""?"Enter the iPhone backup password and press Enter to start "+(pendingStart=="Full"?"Media Backup.":"Quick Backup."):
            saved?"Saved in Windows for this iPhone. Leave blank to use the saved password. "+
                (automaticEnabled?"Automatic backup is on · "+AutoMode(automaticMedia):"Choose an automatic backup mode below to start on connection."):
            "Vault imports automatically after transfer. Remembering a password does not enable automatic backups.");
    }
    void FocusPassword(){
        var field=Get<PasswordBox>("Password");
        field.BringIntoView();
        field.Focus();
        field.SelectAll();
    }
    async Task Start(bool media,bool later=false) {
        string id=Device();
        if(scope!=null)CheckScope();
        var savedCopies=await Api("usb/staged?summary=1");
        if(Device()!=id || usbBusy || importingSaved || (later && pendingStart==""))return;
        bool saved=SavedFor(id) && Password()=="";
        var copies=Arr(savedCopies,"staged").Cast<Row>().Where(r=>
            String.Equals(S(r,"udid"),id,StringComparison.OrdinalIgnoreCase)).ToArray();
        if(readyEncrypted){
            if(!Confirm("A transfer is already saved and waiting for your password. Start another transfer instead of finishing that import?"))return;
        }else if(!later && !saved && Password()=="" && (Yes("KeepPassword") || copies.Any(r=>On(r,"encrypted")))){
            pendingStart=media?"Full":"Quick";
            PasswordHint();
            FocusPassword();
            return;
        }
        if(!Yes("Incremental") && copies.Length>0 && !Confirm("Start a full transfer instead of reusing the saved backup?"))return;
        if(scope!=null)CheckScope();
        Say("Status","Starting backup and automatic import…");
        bool remember=!saved && Yes("KeepPassword") && Password()!="";
        await Api("usb/start",new {udid=id,password=saved?null:Password(),use_saved=saved,
            remember_password=remember,incremental=Yes("Incremental"),include_media=media});
        pendingStart="";
        Flag("KeepPassword").IsChecked=false;
        Get<PasswordBox>("Password").Clear();
        await UsbStatus();
    }
    int logCount, statusRequest, scanRequest;
    bool usbBusy, importingSaved, canCancel;

    void UpdateLog(Row data){
        var box=Box("Logs");
        var lines=Arr(data,"logs");
        string session=S(data,"log_session");
        bool reset=session!=logSession || Convert.ToInt32(data["log_from"])==0;
        if(!reset && lines.Length==0)return;
        double top=box.VerticalOffset;
        bool follow=reset || (box.SelectionLength==0 && top+box.ViewportHeight>=box.ExtentHeight-2);
        int start=box.SelectionStart, length=box.SelectionLength;
        if(reset){
            box.Clear();
            logSession=session;
            logCount=0;
        }
        if(lines.Length>0){
            box.AppendText((logCount==0?"":Environment.NewLine)+String.Join(Environment.NewLine,lines));
            logCount+=lines.Length;
            if(follow)box.ScrollToEnd();
            else {
                box.Select(start,length);
                box.ScrollToVerticalOffset(top);
            }
        }
        B("CopyLog").IsEnabled=B("SaveLog").IsEnabled=logCount>0;
        Say("LogInfo",logCount+" events");
    }

    void UpdateActions(){
        var item=Get<ComboBox>("Sources").SelectedItem as ComboBoxItem;
        bool idle=!driveOffline && !driveWorking && !usbBusy && !importingSaved && !pendingClicks.Overlaps(new[]{"Quick","Full","Pick","ReadyImport","Import","Preview","UnlockLater","LegacyCsv"});
        B("Cancel").IsEnabled=canCancel && !pendingClicks.Contains("Cancel");
        B("Import").IsEnabled=idle && item!=null && !On((Row)item.Tag,"pick_chats");
        B("Preview").IsEnabled=idle && item!=null;
        B("LegacyCsv").IsEnabled=idle;
        B("Quick").IsEnabled=B("Full").IsEnabled=B("Pick").IsEnabled=idle;
        B("ReadyImport").IsEnabled=idle && readyPath!="";
        B("UnlockLater").IsEnabled=idle;
        bool changingAuto=pendingClicks.Overlaps(new[]{"AutoMedia","Remember","Pause","Forget"});
        bool canEnable=idle && credentialsAvailable && !readyEncrypted && !changingAuto;
        B("AutoMedia").IsEnabled=canEnable && !(automaticEnabled && automaticMedia);
        B("Remember").IsEnabled=canEnable && !(automaticEnabled && !automaticMedia);
        B("Pause").IsEnabled=automaticEnabled && !changingAuto;
        B("Forget").IsEnabled=credentialsAvailable && !changingAuto;
        Get<ComboBox>("Sources").IsEnabled=idle && Get<ComboBox>("Sources").Items.Count>0;
    }

    string SourceLabel(Row r){
        return (On(r,"pick_chats")?"Chat selection":On(r,"quick")?"Quick Backup":"Media backup")+
            "   ·   "+Date(r,"updated_at")+"   "+S(r,"device_name")+(On(r,"encrypted")?"   ·   Password required":"");
    }

    async Task FindSaved(){
        int request=++scanRequest;
        Say("SourceInfo","Looking for backups saved by Vault…");
        Row result;
        try { result=await Api("usb/staged?summary=1"); }
        catch {
            if(request==scanRequest)Say("SourceInfo","Could not read saved backups. Check folder access and try again.");
            throw;
        }
        if(request!=scanRequest)return;
        var sources=Get<ComboBox>("Sources");
        var old=sources.SelectedItem as ComboBoxItem;
        string wanted=readyPath!=""?readyPath:old==null?"":S((Row)old.Tag,"path");
        sources.Items.Clear();
        foreach(Row r in Arr(result,"staged")){
            var item=new ComboBoxItem {Tag=r,Content=SourceLabel(r)};
            sources.Items.Add(item);
            if(S(r,"path")==wanted)sources.SelectedItem=item;
        }
        if(sources.Items.Count==1 && readyPath=="")sources.SelectedIndex=0;
        string info=sources.Items.Count==0?"No completed backups found in this 2.0 profile.":
            sources.Items.Count+" saved here. "+(sources.SelectedIndex<0?"Choose a backup below.":"Review the selected backup below.");
        if(usbBusy)info="Vault is busy. A backup being updated may be unavailable until the iPhone finishes. This list will refresh automatically.";
        else if(On(result,"incomplete"))info+=" An unfinished backup cannot be imported.";
        if(On(result,"unreadable"))info+=" Some folders could not be read. Check folder access.";
        if(On(result,"offline"))info="Reconnect the backup drive to see saved backups.";
        Say("SourceInfo",info);
        UpdateActions();
    }

    async Task ImportSaved(Row source,string session=null){
        if(usbBusy || importingSaved)return;
        if(On(source,"pick_chats"))throw new Exception("Preview this backup and select the chats to import.");
        if(On(source,"encrypted") && Password()==""){
            FocusPassword();
            throw new Exception("Enter your backup password above to continue.");
        }
        importingSaved=true;
        UpdateActions();
        try {
            Row filter;
            if(session!=null){
                // A password continues the same USB job. Never infer a source from the dropdown.
                if(scope!=null)CheckScope();
                filter=(Row)(await Api("sync/status"))["sync_filter"];
                if(On(filter,"needs_review"))throw new Exception("Review your privacy settings in Storage first.");
                if(session!=logSession || readyPath!=S(source,"path"))throw new Exception("The saved backup changed. Review it again.");
            }else{
                filter=await ConfirmMerge(source,"Import saved chats and available attachments without USB");
                if(filter==null)return;
            }
            Say("Status","Importing saved backup…");
            bool external=On(source,"external");
            var body=new Row{{"path",S(source,"path")},{"password",Password()},{"kind","itunes_backup"},{"expected_filter",filter}};
            if(!external){
                body["udid"]=S(source,"udid");
                body["remember_password"]=On(source,"encrypted") && Yes("KeepPassword");
                if(session!=null)body["ready_session"]=session;
            }
            await Api(external?"import/local-path":"usb/import-staged",body);
            Flag("KeepPassword").IsChecked=false;
            await Imported();
            Say("Status","Import complete. Open Chats to review your messages.");
        } finally {
            importingSaved=false;
            UpdateActions();
        }
        await Run(UsbStatus);
    }
    async Task EnableAutomatic(bool media){
        var phones=Get<ComboBox>("Phones");
        bool useSaved=phones.SelectedItem==null && phones.Items.Count<2 && !String.IsNullOrEmpty(savedPhone) && Password()=="";
        string phone=useSaved?savedPhone:Device();
        if(!String.IsNullOrEmpty(savedPhone) && !SavedFor(phone))
            throw new Exception("Choose the iPhone saved in Windows or forget its password before switching phones.");
        bool reuse=SavedFor(phone) && Password()=="";
        if(!reuse && Password()==""){
            FocusPassword();
            throw new Exception("Enter the iPhone backup password above, then choose the automatic backup mode.");
        }
        if(scope!=null)CheckScope();
        string prompt="Enable "+AutoMode(media)+" on USB connection for iPhone …"+phone.Substring(Math.Max(0,phone.Length-6))+"?\n\n"+
            (reuse?"Vault will use the password saved in Windows. ":"Vault will save your backup password in Windows Credential Manager. ")+
            "A backup can start now if the phone is connected. Vault imports all chats and syncs your saved selection."+
            (media?"\n\nThis includes available attachments. Vault requests changes since the last Media Backup. The first transfer can be large, and iOS can require a full transfer.":"");
        if(!Confirm(prompt))return;
        await SaveAutomatic(phone,media,reuse?null:Password());
    }
    async Task SaveAutomatic(string phone,bool media,string password){
        await Api("usb/automation",new {action=password==null?"update":"save",udid=phone,password=password,enabled=true,include_media=media});
        Get<PasswordBox>("Password").Clear();
        Flag("KeepPassword").IsChecked=false;
        await UsbStatus();
    }
    void BindBackup() {
        Click("Previous",async()=>{
            if(!Confirm("Copy all saved chats, messages and available original files from the previous Windows Vault on this PC?\n\nThis works only in an empty local 2.0 vault. The old vault and backups stay in place. No cloud upload or phone connection will start."))return;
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
        Get<ComboBox>("Phones").SelectionChanged+=(s,e)=>{
            pendingStart="";
            if(!readyEncrypted && e.RemovedItems.Count>0){
                Get<PasswordBox>("Password").Clear();
                Flag("KeepPassword").IsChecked=false;
            }
            PasswordHint();
        };
        Get<PasswordBox>("Password").PreviewKeyDown+=(s,e)=>{
            if(e.Key!=Key.Enter || e.IsRepeat || Password()=="")return;
            string action=readyEncrypted?"ReadyImport":pendingStart;
            if(action=="" || !B(action).IsEnabled)return;
            e.Handled=true;
            B(action).RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        };
        Click("UnlockLater",()=>pendingStart==""?Task.FromResult(0):Start(pendingStart=="Full",true));
        Click("Quick",()=>Start(false));
        Click("Full",()=>Start(true));
        Click("Cancel",async()=>{if(Confirm("Cancel this transfer?"))await Api("usb/cancel",new {});});
        Click("AutoMedia",()=>EnableAutomatic(true));
        Click("Remember",()=>EnableAutomatic(false));
        Click("Pause",async()=>{await Api("usb/automation",new {action="update",udid=savedPhone,enabled=false,include_media=automaticMedia});await UsbStatus();});
        Click("Forget",async()=>{if(Confirm("Stop automatic backups and forget the saved iPhone password?"))await Api("usb/automation",new {action="forget"});await UsbStatus();});
        Click("ViewImported",()=>{tabs.SelectedIndex=0;return Task.FromResult(0);});
        Click("CopyLog",()=>{
            Clipboard.SetText(Box("Logs").Text);
            Say("LogInfo","Copied all "+logCount+" events");
            return Task.FromResult(0);
        });
        Click("SaveLog",()=>{
            var dialog=new SaveFileDialog {FileName="Vault-backup-"+DateTime.Now.ToString("yyyyMMdd-HHmmss")+".txt",Filter="Text file|*.txt",OverwritePrompt=true};
            if(dialog.ShowDialog(Window)==true){
                using(var file=new FileStream(dialog.FileName,FileMode.CreateNew,FileAccess.Write))
                using(var writer=new StreamWriter(file,Encoding.UTF8))writer.Write(Box("Logs").Text);
                Say("LogInfo","Saved all "+logCount+" events");
            }
            return Task.FromResult(0);
        });
        Click("LogEnd",()=>{
            Box("Logs").Select(Box("Logs").Text.Length,0);
            Box("Logs").ScrollToEnd();
            return Task.FromResult(0);
        });
        Click("LegacyCsv",ImportOlderCsv);
        Click("Staged",FindSaved);
        Click("ReadyImport",async()=>{
            string path=readyPath;
            if(path=="")return;
            if(readyEncrypted && readyPhone!=""){
                var ready=new Row{{"path",path},{"encrypted",true},{"udid",readyPhone}};
                await ImportSaved(ready,logSession);
                return;
            }
            // The completed job already identifies the exact saved source.
            // Do not depend on a directory rescan or choose another phone.
            var sources=Get<ComboBox>("Sources");
            ++scanRequest;
            var item=sources.Items.Cast<ComboBoxItem>().FirstOrDefault(i=>S((Row)i.Tag,"path")==path && !On((Row)i.Tag,"external"));
            if(item==null){
                item=new ComboBoxItem {Content="Just saved on this PC",Tag=new Row{{"path",path},{"encrypted",readyEncrypted}}};
                sources.Items.Add(item);
            }
            sources.SelectedItem=item;
            await ImportSaved((Row)item.Tag);
        });
        BindPicker();
        Click("Import",async()=>{
            var item=Get<ComboBox>("Sources").SelectedItem as ComboBoxItem;
            if(item!=null)await ImportSaved((Row)item.Tag);
        });
        Click("Local",()=>{
            string folder=Choose();
            if(folder!=null) SelectFolder(folder);
            return Task.FromResult(0);
        });
    }
    async Task ImportOlderCsv(){
        if(scope!=null)CheckScope();
        var dialog=new OpenFileDialog {Filter="Older WhatsApp CSV|*.csv",CheckFileExists=true};
        if(dialog.ShowDialog(Window)!=true)return;
        string path=dialog.FileName;
        Say("CsvInfo","Checking the CSV against your vault…");
        try{
            var report=await Api("import/legacy-csv",new {path=path,dry_run=true});
            string summary=String.Format("{0:N0} rows · {1:N0} new messages · {2:N0} new chats · {3:N0} matched text · {4:N0} matched attachments · {5:N0} uncertain attachments skipped · {6:N0} repeated rows · {7:N0} invalid · {8:N0} ambiguous chats · {9:N0} ambiguous times",
                report["rows"],report["new"],report["new_chats"],report["matched"],report["matched_attachments"],report["uncertain_attachments"],report["duplicates"],report["invalid"],report["ambiguous_chats"],report["ambiguous_times"]);
            Say("CsvInfo",summary+" · Nothing imported.");
            if(Convert.ToInt32(report["new"])==0)return;
            var filter=(Row)report["sync_filter"];
            string sync=S(report,"sync_folder");
            string sharing=sync==""?"Local vault only.":(S(filter,"mode")=="all"?"All chats":"Your selected chats and name matches")+" will sync to "+sync;
            if(!Confirm("Add new messages from "+Path.GetFileName(path)+"?\n\n"+summary+
                "\n\nNew York time. Ambiguous or invalid rows will be skipped. Existing messages stay unchanged.\n"+sharing))return;
            if(scope!=null)CheckScope();
            Say("CsvInfo","Adding messages and refreshing your archive…");
            var result=await Api("import/legacy-csv",new {path=path,dry_run=false,confirm=true,plan=report["plan"],expected_filter=filter});
            var hooks=(Row)result["hooks"];
            Say("CsvInfo",CountText(result["new"],"new message")+" imported."+
                (hooks.ContainsKey("cloud_sync_error")?" Check Storage. Folder sync needs attention.":"")+
                (hooks.ContainsKey("ai_archive_error")?" Archive refresh needs attention.":""));
            await Imported();
        }catch(Exception error){Say("CsvInfo",error.Message);}
    }
    void SelectFolder(string folder){
        ++scanRequest;
        var sources=Get<ComboBox>("Sources");
        sources.SelectedIndex=-1;
        if(!File.Exists(Path.Combine(folder,"Manifest.db")) || !File.Exists(Path.Combine(folder,"Manifest.plist")))
            throw new Exception("No iPhone backup found in "+folder+". Choose the folder containing Manifest.db and Manifest.plist. Nothing imported.");
        var item=new ComboBoxItem{Content=folder,Tag=new Row{{"path",folder},{"external",true}}};
        sources.Items.Add(item);
        sources.SelectedItem=item;
        Say("SourceInfo","Selected a backup folder on this PC.");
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
        sources.SelectionChanged+=(s,e)=>{UpdateActions();source=null;panel.Visibility=Visibility.Collapsed;};
        Click("Pick",async()=>{
            string phone=Device();
            if(!Confirm("Prepare a new list of chats by USB? After it completes, choose Find local Vault backups and preview the Pick chats entry."))return;
            await Api("usb/start",new {udid=phone,pick_chats=true,password=Password(),incremental=Yes("Incremental")});
            Get<PasswordBox>("Password").Clear();
            await UsbStatus();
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
    async Task PollPhone(){
        if(polling || (!Window.IsVisible && ticks%8!=0 && !usbBusy))return;
        polling=true;
        try{ await UsbStatus(); }
        catch(Exception){Activity("PhoneActivity","iPhone   ·   Waiting for a status update",0);}
        finally{polling=false;}
    }
    // Measure only an uninterrupted step. A USB progress value can restart mid-transfer.
    sealed class Estimate {
        string key="";
        double initial,previous,start,last;
        readonly System.Diagnostics.Stopwatch watch=System.Diagnostics.Stopwatch.StartNew();
        internal string Remaining(string step,double percent){
            double now=watch.Elapsed.TotalSeconds;
            if(key!=step || percent<previous || percent<=0){
                key=step;initial=previous=percent;start=last=now;
            }
            if(percent<=0)return "   ·   Time left unknown";
            if(percent>=100)return "   ·   Finishing step";
            if(percent>previous){previous=percent;last=now;}
            if(now-last>30)return "   ·   Waiting for progress";
            if(percent<=initial || now-start<3)return "   ·   Estimating time left…";
            double left=(100-percent)*(now-start)/(percent-initial);
            return "   ·   About "+Duration(Math.Ceiling(left))+" left in step";
        }
    }
    readonly Estimate phoneEstimate=new Estimate(), folderEstimate=new Estimate();
    void Activity(string name,string text,double percent){
        Say(name,text);
        Get<TextBlock>(name).Visibility=text==""?Visibility.Collapsed:Visibility.Visible;
        var bar=Get<ProgressBar>(name+"Bar");
        bar.Value=percent;
        bar.Visibility=percent>0?Visibility.Visible:Visibility.Collapsed;
    }
    static string GB(object bytes){
        double n=Convert.ToDouble(bytes);
        return n>0 && n<10000000?"<0.01 GB":(n/1000000000.0).ToString("N2")+" GB";
    }
    bool driveOffline,driveWorking;
    string driveCleanup="",drivePath="",driveProgress="";
    void BackupStorage(Row data){
        var storage=(Row)data["storage"];
        string root=S(storage,"staging"), path=S(data,"backup_folder");
        bool external=On(storage,"external"), offline=On(storage,"offline");
        if(offline!=driveOffline || root!=drivePath){
            lastScan="";
            if(driveOffline && !offline)nextSync=DateTime.UtcNow;
            if(offline)SyncLabel("Sync paused · Reconnect backup drive");
        }
        driveOffline=offline;
        drivePath=root;
        driveProgress=S(storage,"progress");
        driveCleanup=S(storage,"cleanup");
        B("DriveChoose").Visibility=external?Visibility.Collapsed:Visibility.Visible;
        B("DriveClean").Visibility=driveCleanup==""?Visibility.Collapsed:Visibility.Visible;
        B("DriveClean").Content="Free verified local copies… ("+GB(storage["copied_bytes"])+" originally copied)";
        string note="Backup drive disconnected or unrecognized. Reconnect it for backups, media and sync. You can still read chats.";
        Say("DriveStatus",driveProgress!=""?driveProgress:offline?note:external?
            "Connected   ·   "+Path.GetDirectoryName(root)+"   ·   "+(Value(storage,"free_bytes")==null?"Free space unknown":GB(storage["free_bytes"])+" free"):
            "This PC   ·   "+S(storage,"vault"));
        if(On(data,"staged_import"))path=S(data,"ready_path");
        string drive=Path.GetPathRoot(root).TrimEnd(Path.DirectorySeparatorChar);
        object free=Value(storage,"free_bytes");
        string saved=On(data,"staged_import")?"Saved backup on this PC":
            (On(data,"exact_bytes")?"":"≈ ")+GB(data["kept_bytes"])+" saved this USB transfer";
        if(S(data,"status")=="idle")saved="USB backup storage";
        Say("BackupSpace",saved+"   ·   "+drive+"   "+(free==null?"Free space unavailable":GB(free)+" free"));
        Say("BackupLocation","USB backup   "+(path==""?root:path));
        if(offline){
            Say("BackupSpace",note);
            Say("BackupLocation","Last known backup location   "+root);
        }
        Say("VaultLocation",external?"Chats   "+S(storage,"vault")+
            (Value(storage,"local_free")==null?"":"   ·   "+GB(storage["local_free"])+" free")+
            (offline?"":"\nOriginal media   "+S(storage,"media")):"Imported chats and media   "+S(storage,"vault"));
    }
    async Task UsbStatus(){
        int request=++statusRequest;
        var data=await Api("usb/status?log_session="+logSession+"&log_from="+logCount);
        if(request!=statusRequest)return;
        BackupStorage(data);
        var auto=(Row)data["automation"];
        savedPhone=S(auto,"udid");
        credentialsAvailable=On(auto,"available");
        automaticEnabled=On(auto,"enabled");
        automaticMedia=On(auto,"include_media");
        string phoneLabel=savedPhone==""?"":"   ·   iPhone …"+savedPhone.Substring(Math.Max(0,savedPhone.Length-6));
        Say("AutoLabel","Automatic backup on USB connection   ·   "+(automaticEnabled?AutoMode(automaticMedia):"Off")+phoneLabel);
        B("Pause").Visibility=automaticEnabled?Visibility.Visible:Visibility.Collapsed;
        B("Forget").Visibility=savedPhone!="" || S(auto,"notice")!=""?Visibility.Visible:Visibility.Collapsed;
        Say("AutoHint",S(auto,"notice")!=""?S(auto,"notice"):!credentialsAvailable?"Windows Credential Manager is unavailable.":
            !automaticEnabled?"Choose a mode once. Leave Vault running in the tray and unlock your iPhone when prompted.":
            automaticMedia?"Vault requests changes from the last Media Backup, then imports and updates your paired folder.":
            "Choose Messages + media to include new attachments when you connect.");
        var state=S(data,"status");
        bool active=state=="running" || state=="importing";
        bool wasBusy=usbBusy;
        usbBusy=active;
        canCancel=state=="running";
        string phase=S(data,"phase");
        readyPath=(!active && !On(data,"pick_chats"))?S(data,"ready_path"):"";
        bool needsPassword=readyPath!="" && phase=="awaiting_password";
        bool prompt=needsPassword && (!readyEncrypted || logSession!=S(data,"log_session") || (state=="error" && lastScan!=logSession+":"+state+":"+readyPath));
        readyEncrypted=needsPassword;
        readyPhone=readyPath==""?"":S(data,"udid");
        if(active || needsPassword)pendingStart="";
        PasswordHint();
        Get<Border>("ReadyPanel").Visibility=readyPath==""?Visibility.Collapsed:Visibility.Visible;
        B("ReadyImport").Content=needsPassword?"Unlock and import":"Import Ready Backup Now";
        if(readyPath!="")Say("ReadyInfo",needsPassword?
            (state=="error"?"Incorrect password. Try again above. Your backup is saved.":"Transfer saved. You can disconnect the iPhone. Enter the password above to finish."):
            "Backup saved. Retry the import without another USB transfer.");
        if(prompt && tabs.SelectedIndex==1 && Window.IsActive)FocusPassword();
        UpdateActions();
        var bar=Get<ProgressBar>("Progress");
        double percent=Convert.ToDouble(data["percent"]);
        bar.Value=percent;
        bar.Visibility=percent>0?Visibility.Visible:Visibility.Collapsed;
        string stage=S(data,"stage_label");
        if(phase=="completed" && Value(data,"last_report")!=null)stage="Import complete";
        if(phase=="awaiting_password")stage="USB transfer complete · Import pending";
        if(phase=="error" && On(data,"backup_saved"))stage="Backup saved · Import stopped";
        if(On(data,"automatic"))stage="Automatic · "+AutoMode(On(data,"include_media"))+"   ·   "+stage;
        if(percent>0 && phase!="error")stage+="   ·   "+percent.ToString("0.#")+"%";
        else if(active)stage+="   ·   No percentage available yet";
        if(active && phase=="listing")stage="Waiting for iPhone to report changes";
        if(active && (phase=="archiving" || phase=="importing" || phase=="syncing"))
            stage=S(data,"message")+(percent>0?"   ·   "+percent.ToString("0.#")+"%":"");
        if(state=="idle" && folderRunning)stage="iPhone idle   ·   Folder sync running above";
        string phone=state=="idle"?"":stage;
        if(state=="idle" && Get<TextBlock>("Status").Text.Contains("A USB operation is still running")){
            Say("Status","");
        }
        if(active){
            phone+="   ·   Elapsed "+Duration(data["elapsed"])+phoneEstimate.Remaining(S(data,"log_session")+phase,percent);
            if(Get<TextBlock>("Status").Text.Contains("A USB operation is still running"))Say("Status","");
        }else if(state=="completed" && phase=="completed"){
            phone+="   ·   "+Duration(data["elapsed"]);
            if(Value(data,"finished_at")!=null)phone+="   ·   "+When(data,"finished_at");
            if(On(data,"archive_warning"))phone+="   ·   Archive needs attention";
            if(S(data,"media_notice")!="")phone+="   ·   Media pending";
        }
        Activity("PhoneActivity",phone==""?"":"iPhone   ·   "+phone,active?percent:0);
        if(driveProgress!="")Activity("PhoneActivity",driveProgress,0);
        else if(driveOffline && !active)Activity("PhoneActivity","Reconnect your backup drive for media, backup and sync. Text chats are available.",0);
        Say("Stage",stage);
        string counts=state=="running"?"   ·   "+S(data,"kept_files")+" files saved   ·   "+S(data,"discarded_files")+" skipped":"";
        var report=Value(data,"last_report") as Row;
        bool done=state=="completed" && report!=null;
        B("ViewImported").Visibility=done?Visibility.Visible:Visibility.Collapsed;
        string details=S(data,"message");
        if(done && Value(data,"finished_at")!=null)
            Say("LastPhone","Last successful phone import   ·   "+When(data,"finished_at"));
        if(done){
            details=String.Format("{0:N0} new messages   ·   {1:N0} already in Vault   ·   {2:N0} new media files   ·   {3:N0} reused",
                report["messages_added"],report["messages_skipped"],report["media_added"],report["media_deduped"]);
            int unavailable=Convert.ToInt32(report["media_unavailable"]);
            if(unavailable>0)details+=String.Format("\n{0:N0} attachment references could not be matched safely. Messages were kept. Check Storage for coverage.",unavailable);
            string original=S(report,"detail");
            if(original!="" && S(data,"message").StartsWith(original))details+=S(data,"message").Substring(original.Length);
            if(!On(data,"include_media"))details+="\nMessages only. Existing media was kept.";
        }
        if(S(data,"media_notice")!="" && phase!="error")details+="\n"+S(data,"media_notice");
        if(On(data,"automatic") && S(data,"transfer_mode")=="full" && S(data,"full_reason")!="")
            details+="\n"+S(data,"full_reason")+".";
        if(S(data,"credential_notice")!="")details+="\n"+S(data,"credential_notice");
        if(state=="idle" && folderRunning)details="You can follow folder progress on every tab.";
        Say("ProgressLabel",details+counts);
        UpdateLog(data);
        string key=logSession+":"+state+":"+readyPath;
        if(tabs.SelectedIndex==1 && key!=lastScan){
            lastScan=key;
            await Run(FindSaved);
        }
        if(!active && wasBusy && state=="completed")
            Say("Status",readyPath!=""?"Saved locally. Import without USB.":On(data,"pick_chats")?"Preview your saved chat list below.":"Import complete.");
        if(state=="completed" && Value(data,"last_report")!=null && lastJob!=S(data,"started_at") && !On(data,"pick_chats") && !On(data,"staged_import")){
            lastJob=S(data,"started_at");await Imported();
        }

    }
    string Choose(){
        using(var dialog=new System.Windows.Forms.FolderBrowserDialog())
            return dialog.ShowDialog(this)==System.Windows.Forms.DialogResult.OK?dialog.SelectedPath:null;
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
        if(!background){
            var reader=(Row)((Row)reply["cloud_sync"])["reader"];
            Box("ReaderName").Text=S(reader,"pc_name");
            Get<ComboBox>("ReaderZone").Text=S(reader,"time_zone");
        }
        scope=(Row)reply["sync_filter"];
        StorageOverview(reply);
        Flag("Index").IsChecked=On((Row)reply["ai_archive"],"enabled");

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
    // Poll separately from the operation that owns sync_lock, including auto sync and USB imports.
    readonly DispatcherTimer folderTimer=new DispatcherTimer();
    bool folderPolling, folderRunning, manualSync;
    string lastRenderedRun="", lastTransfer="";
    static string Duration(object seconds){
        var t=TimeSpan.FromSeconds(Convert.ToDouble(seconds));
        return String.Format("{0:00}:{1:00}:{2:00}",(int)t.TotalHours,t.Minutes,t.Seconds);
    }
    static string Outgoing(Row reply){
        var c=(Row)reply["coverage"];
        var f=(Row)reply["sync_filter"];
        return String.Format("{0:N0} chats   ·   {1:N0} messages   ·   {2:N0} linked originals",
            Arr(f,"effective_chat_ids").Length,c["messages"],c["originals"]);
    }
    void FolderControls(){
        bool available=!folderRunning && !autoRunning && !manualSync;
        foreach(string key in new[]{"SyncNow","Unshare","SaveScope","Reload"})
            B(key).IsEnabled=available && !pendingClicks.Contains(key);
        B("SyncNow").Content=available?"Sync now":"Syncing…";
        B("Share").IsEnabled=scope!=null && !pendingClicks.Contains("Share") && available;
    }
    void StorageOverview(Row reply){
        var cloud=(Row)reply["cloud_sync"];
        var filter=(Row)reply["sync_filter"];
        bool connected=On(cloud,"configured");
        string folderPath=S(cloud,"sync_folder");

        Say("LocalPath",S(cloud,"local_folder"));
        Say("LocalCounts",String.Format("{0:N0} chats   ·   {1:N0} messages   ·   {2:N0} originals",
            cloud["local_chats"],cloud["local_messages"],cloud["local_originals"]));
        Say("Mode",connected?(On(cloud,"reachable")?"Saved to":"Folder offline"):"Where should Vault save your chats?");
        uploadFolder=folderPath;
        Get<StackPanel>("UploadPanel").Visibility=connected?Visibility.Visible:Visibility.Collapsed;
        bool directUpload=On(cloud,"direct"), paused=On(cloud,"upload_paused");
        Say("UploadMode",(paused?"Paused · ":"")+(directUpload?"Direct OneDrive media · Chats use folder sync":"Media copied through the local folder"));
        B("ResumeUpload").Visibility=directUpload && paused?Visibility.Visible:Visibility.Collapsed;
        B("StopUpload").Visibility=paused?Visibility.Collapsed:Visibility.Visible;
        B("FolderUpload").Visibility=directUpload || paused?Visibility.Visible:Visibility.Collapsed;
        B("DirectUpload").Content=directUpload?"Reconnect OneDrive":"Upload media directly to OneDrive";
        Say("Shared",connected?folderPath:"This PC only");
        lastTransfer=TransferText(Value(cloud,"last_transfer") as Row);
        Say("Scope","Outgoing selection   ·   "+Outgoing(reply));
        Say("ScopeDetail",On(filter,"needs_review")?"Review your privacy settings before connecting.":
            S(filter,"mode")=="all"?"All current and future chats, including available attachments.":"Only selected chats and name matches, including available attachments.");
        B("Share").Content=connected?"Change location":"Choose folder";
        B("OpenReadable").Visibility=B("Unshare").Visibility=B("SyncNow").Visibility=B("OpenShared").Visibility=connected?Visibility.Visible:Visibility.Collapsed;
        FolderControls();
        Say("ReadableHint",connected?"Open recent for the last 14 days or chats_index.csv for older messages.":"");
        Say("ProviderInfo",connected?
            "One sync updates chats, media and readable files every five minutes, including in the tray. Anyone with folder access can read them. Check your sync app for upload completion.":
            "Choose an empty private folder or select an existing Vault folder from another PC. Use a shared location to sync across computers.");
        Say("LastSuccess",!connected?"":Value(cloud,"last_success_ts")==null?"No successful folder sync recorded yet.":
            "Last successful folder sync on this PC   ·   "+When(cloud,"last_success_ts"));
        if(folderRunning)return;
        var bar=Get<ProgressBar>("FolderBar");
        bar.Visibility=Visibility.Collapsed;
        Say("FolderCounts","");
        Say("SyncInfo","");
        if(!connected){
            Say("FolderStage","Your chats are saved locally");
            Say("FolderCounts","Choose a folder to combine histories across PCs. Your existing chats stay here.");
            return;
        }
        var report=Value(cloud,"last_report") as Row;
        if(!On(cloud,"reachable")){
            Say("FolderStage","Sync folder unavailable");
            Say("FolderCounts","Reconnect the original folder. Vault will retry automatically.");
        }else if(On(cloud,"readable_pending")){
            Say("FolderStage","Preparing AI-readable chats");
            Say("FolderCounts","Vault updates these files automatically in your saved folder.");
        }else if(Convert.ToInt64(cloud["unpushed_messages"])>0 || Convert.ToInt64(cloud["pending_remote_bundles"])>0 || On(cloud,"ai_cleanup_pending")){
            Say("FolderStage","Changes pending");
            Say("FolderCounts",CountText(cloud["unpushed_messages"],"message")+" to copy   ·   "+CountText(cloud["pending_remote_bundles"],"incoming bundle")+" to check");
        }else if(report==null)Say("FolderStage","Ready to check the folder");
        else if(Convert.ToInt64(report["messages_deferred"])>0 || Convert.ToInt64(report["bundles_pending"])>0 || On(report,"ai_cleanup_pending")){
            Say("FolderStage","Last sync incomplete · Check again");
        }else{
            Say("FolderStage","Folder up to date   ·   100%");
            Say("FolderCounts","Elapsed "+Duration(report["elapsed"]));
        }
        if(report!=null)ShowTransfer(report);
    }
    string TransferText(Row report){
        if(report==null)return "";
        return String.Format("Last transfer on this PC  {0}   ·   {1:N0} messages and {2:N0} files sent   ·   {3:N0} messages and {4:N0} files received",
            When(report,"synced_at"),report["messages_pushed"],report["media_pushed"],report["messages_pulled"],report["media_pulled"]);
    }
    void ShowTransfer(Row report){
        bool changed=new[]{"messages_pushed","messages_pulled","media_pushed","media_pulled"}.Any(key=>Convert.ToInt64(report[key])>0);
        if(changed)lastTransfer=TransferText(report);
        string info=lastTransfer;
        if(Convert.ToInt64(report["messages_deferred"])>0)
            info+="\n"+CountText(report["messages_deferred"],"message")+" held for missing or locked attachments.";
        if(Convert.ToInt64(report["bundles_pending"])>0)
            info+="\n"+CountText(report["bundles_pending"],"incoming bundle")+" incomplete. Vault will retry.";
        if(On(report,"ai_cleanup_pending"))info+="\nArchive cleanup pending. Earlier shared copies may still be readable.";
        Say("SyncInfo",info);
    }
    readonly Estimate savedEstimate=new Estimate();
    void SavedActivity(Row saved){
        if(saved==null){Activity("SavedActivity","",0);return;}
        double n=Convert.ToDouble(saved["done"]), total=Convert.ToDouble(saved["total"]);
        double pct=total>0?100*n/total:0;
        string step=S(saved,"stage");
        string label="Apple backup   ·   "+step+"   ·   Elapsed "+Duration(saved["elapsed"]);
        if(total>0)label+=String.Format("   ·   {0:N0} of {1:N0}   ·   {2:0.#}%",n,total,pct);
        Activity("SavedActivity",label+savedEstimate.Remaining(S(saved,"start")+step.Split('·')[0]+total,pct),pct);
    }
    async Task PollFolder(){
        if(folderPolling || (!Window.IsVisible && !folderRunning && !autoRunning && !manualSync))return;
        folderPolling=true;
        int current=pairing;
        try{
            var data=await Api("sync/progress");
            if(current!=pairing)return;
            SavedActivity(Value(data,"saved_import") as Row);
            RenderFolder(data);
        }catch(Exception){
            lastRenderedRun="";
            Activity("FolderActivity","Folder   ·   Waiting for a progress update",0);
            Say("FolderCounts","Waiting for a progress update from Vault…");
        }finally{folderPolling=false;}
    }
    void RenderFolder(Row data){
        string run=S(data,"run"), state=S(data,"state");
        if(state=="idle"){
            Activity("FolderActivity","",0);
            lastRenderedRun="";
            if(folderRunning){folderRunning=false;FolderControls();}
            return;
        }
        if(state!="running" && !folderRunning && lastRenderedRun==run+state)return;
        folderRunning=state=="running";
        FolderControls();
        var bar=Get<ProgressBar>("FolderBar");
        string elapsed=Duration(data["elapsed"]);
        if(folderRunning){
            long total=Convert.ToInt64(data["total"]),done=Convert.ToInt64(data["done"]);
            bar.Visibility=total>0?Visibility.Visible:Visibility.Collapsed;
            string step=S(data,"stage");
            string counts="Elapsed "+elapsed;
            if(total>0){
                bar.Value=100.0*done/total;
                step+="   ·   "+Math.Floor(bar.Value)+"% of this step";
                counts=String.Format("{0:N0} of {1:N0} processed   ·   {2:N0} left   ·   ",done,total,total-done)+counts;
            }
            counts+=folderEstimate.Remaining(run+S(data,"stage")+":"+total,total>0?bar.Value:0);
            Activity("FolderActivity","Folder   ·   "+step+"   ·   "+counts,total>0?bar.Value:0);
            Say("FolderStage",step);
            Say("FolderCounts",counts);
            Say("SyncInfo",S(data,"stage").Contains("outgoing originals")?
                "Vault checks attachments before writing the messages. You can leave it running in the tray.":
                "You can use Chats or close the window to keep syncing in the tray.");
            return;
        }
        lastRenderedRun=run+state;
        bar.Visibility=Visibility.Collapsed;
        if(state=="failed"){
            Activity("FolderActivity","Folder sync interrupted   ·   "+elapsed+"   ·   Check the drive",0);
            Say("FolderStage","Folder sync interrupted");
            Say("FolderCounts","Check the folder and your sync app. Vault will retry automatically.");
            Say("SyncInfo","");
            return;
        }
        var report=(Row)data["report"];
        ShowTransfer(report);
        bool complete=state=="complete";
        Activity("FolderActivity",complete?
            "Folder sync complete on this PC   ·   100%   ·   "+elapsed+"   ·   "+When(report,"synced_at")+"   ·   Check your cloud app for upload status":
            (On(data,"index_pending")?"Local AI archive pending":"Folder changes pending")+"   ·   "+elapsed+"   ·   Vault will retry",0);
        Say("FolderStage",complete?"Folder up to date   ·   100%":"Some changes still pending");
        Say("FolderCounts","Elapsed "+elapsed+(complete?"":"   ·   Vault will retry automatically."));
        if(complete)Say("Mode","Saved to");
        if(complete)Say("LastSuccess","Last successful folder sync on this PC   ·   "+When(report,"synced_at"));
    }
    void ReviewPrivacy(){
        var panel=Get<Expander>("PrivacyPanel");
        panel.IsExpanded=true;
        panel.UpdateLayout();
        panel.BringIntoView();
        Flag("All").Focus();
    }
    bool ConfirmFolder(Row destination, Row reply){
        string path=S(destination,"folder");
        string previous=S(destination,"previous");
        string title=S(destination,"identity")==""?"Save to this folder?":"Use this existing Vault?";
        var panel=new StackPanel {Margin=new Thickness(22)};
        var dialog=new Window {Owner=Window, Title=title, Width=530, SizeToContent=SizeToContent.Height,
            MaxHeight=SystemParameters.WorkArea.Height-25, WindowStartupLocation=WindowStartupLocation.CenterOwner,
            Content=new ScrollViewer {Content=panel,VerticalScrollBarVisibility=ScrollBarVisibility.Auto},
            Background=Brushes.White, Foreground=Window.Foreground, FontSize=14};
        panel.Children.Add(new TextBlock {Text=title,FontSize=21,FontWeight=FontWeights.SemiBold});
        var filter=(Row)reply["sync_filter"];
        foreach(string line in new[]{
            path, Outgoing(reply),
            S(filter,"mode")=="all"?"Share all current and future chats.":"Share selected chats and matching names only.",
            previous!="" && previous!=path?"The old folder stays intact and stops syncing. This PC keeps its history.":"Your history stays on this PC. Deletions are not mirrored.",
            "Vault merges incoming chats now and every five minutes. Conflicting versions are kept separately.",
            "Anyone with access can read chat pages, CSV files, attachments and extracted text. Use a private folder."
        })panel.Children.Add(new TextBlock{Text=line,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,12,0,0)});
        var actions=new WrapPanel{HorizontalAlignment=HorizontalAlignment.Right,Margin=new Thickness(0,16,0,0)};
        var cancel=new Button{Content="Cancel",IsCancel=true,Style=B("Unshare").Style};
        var start=new Button{Content="Save and continue",Style=B("Share").Style};
        start.Click+=(s,e)=>dialog.DialogResult=true;
        actions.Children.Add(cancel);
        actions.Children.Add(start);
        panel.Children.Add(actions);
        return dialog.ShowDialog()==true;
    }
    async Task Share(bool disconnect){
        Say("FolderWarning","");
        try{
            try{CheckScope();}
            catch(Exception){
                ReviewPrivacy();
                throw new Exception("Save your privacy settings or reload the saved selection before connecting.");
            }
            string folder=disconnect?"":Choose();
            if(folder==null)return;
            var reviewed=scope;
            if(disconnect){
                if(!Confirm("Stop syncing this PC? Your local history and copies already in the shared folder will remain."))return;
                await Api("sync/config",new {expected_filter=reviewed,sync_folder=folder,storage_v2=true});
            }else{
                var destination=await Api("sync/config",new {expected_filter=reviewed,sync_folder=folder,storage_v2=true,inspect=true});
                var reply=await Api("sync/status");
                CheckScope();
                if(scope!=reviewed)throw new Exception("The selection changed. Review it before connecting.");
                if(!ConfirmFolder(destination,reply))return;
                CheckScope();
                await Api("sync/config",new {expected_filter=reviewed,sync_folder=folder,storage_v2=true,destination=destination});
            }
            ++pairing;
            folderRunning=false;
            lastRenderedRun="";
            SyncLabel("");
            await Archive();
            if(!disconnect)await AutoSync();
        }catch(Exception ex){
            Say("FolderWarning",ex.Message);
            MessageBox.Show(Window,ex.Message,"Vault location",MessageBoxButton.OK,MessageBoxImage.Information);
        }
    }
    async Task OpenStorageFolder(string target){
        var result=await Api("system/open-folder",new {target=target});
        if(!On(result,"opened"))Say("FolderWarning","Open this path in File Explorer  "+S(result,"path"));
    }
    string uploadFolder="";
    async Task UploadAction(string action){
        try {
            if(action!="pause"){
                CheckScope();
                if(action!="resume" && MessageBox.Show(Window,action=="direct"?
                    "Sign in through rclone with the Microsoft account for this folder. Grant file access to upload selected originals directly. Chats and indexes still use folder sync. Enable Files On-Demand and turn off Always keep on this device. Continue?":
                    "Copy new media into the local sync folder again? This can use substantial disk space.",
                    "Media uploads",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes)return;
            }
            Say("UploadInfo",action=="direct"?"Complete Microsoft sign-in in your browser. Checking the folder ID…":"Updating uploads…");
            await Api("storage/upload",new {action=action,folder=uploadFolder,expected_filter=scope});
            Say("UploadInfo",action=="pause"?"Pause requested. Current writes may finish.":"Ready. Vault will check existing originals before sending missing files.");
            if(action!="pause")nextSync=DateTime.UtcNow;
            await Archive(true);
        } catch(Exception error){Say("UploadInfo",error.Message);}
    }
    string mergeReview="";
    void ResetMerge(){
        mergeReview="";
        B("MergeTrial").Visibility=B("MergePublish").Visibility=Visibility.Collapsed;
        Say("MergeSummary","Select two distinct folders and compare bundles. Preview may download bundles.");
    }
    void SetMergeFolder(string name){
        var folder=Choose();
        if(folder==null)return;
        var list=Get<ComboBox>(name);
        if(!list.Items.Contains(folder))list.Items.Add(folder);
        list.SelectedItem=folder;
    }
    async Task MergeAction(string action){
        var first=Get<ComboBox>("MergeFirst");
        var second=Get<ComboBox>("MergeSecond");
        string path=null;
        if(action=="preview" && (first.SelectedItem==null || second.SelectedItem==null)){
            Say("MergeSummary","Select both source folders first.");return;
        }
        if(action=="trial" || action=="publish" || action=="backup"){
            path=Choose();
            if(path==null)return;
            if(!Confirm(action=="backup"?
                "Save this PC’s private database, local originals and USB backups to "+path+"? Use an unsynced private disk with enough free space.":
                action=="trial"?
                "Is this private storage outside all cloud folders? Vault will download and verify both folders, copy this PC's database, local media and USB backups, then test the merge. The other PC's private profile must be backed up separately. Continue in "+path+"?":
                "Anyone with access will receive both folders’ entire bundle histories and referenced media, regardless of current chat filters. Verify both PC backups and the trial first. Create a new shared Vault in this empty folder?\n"+path))return;
        }
        var panel=Get<StackPanel>("MergeSources");
        panel.IsEnabled=false;
        B("MergeBackup").IsEnabled=B("MergeFind").IsEnabled=B("MergePreview").IsEnabled=B("MergeTrial").IsEnabled=B("MergePublish").IsEnabled=false;
        Say("MergeProgress","Checking folders…");
        try{
            var task=Api("merge",new {action=action,first=first.SelectedItem,second=second.SelectedItem,
                path=path,review=mergeReview,confirm=path!=null});
            while(await Task.WhenAny(task,Task.Delay(1200))!=task){
                try{Say("MergeProgress",S(await Api("merge/progress"),"progress"));}catch(IOException){}
            }
            var result=await task;
            ResetMerge();
            if(action=="find"){
                first.Items.Clear();second.Items.Clear();
                foreach(var folder in Arr(result,"folders")){first.Items.Add(folder);second.Items.Add(folder);}
                if(first.Items.Count>0)first.SelectedIndex=0;
                if(second.Items.Count==2)second.SelectedIndex=1;
                Say("MergeSummary",first.Items.Count+" found. Browse for any other Vault folder. Compare reads bundles only.");
                return;
            }
            mergeReview=S(result,"review");
            Say("MergeSummary",S(result,"summary"));
            if(S(result,"next")=="trial")B("MergeTrial").Visibility=Visibility.Visible;
            if(S(result,"next")=="publish")B("MergePublish").Visibility=Visibility.Visible;
        }catch(Exception ex){
            ResetMerge();
            Say("MergeSummary",ex.Message+" Do not use incomplete copies. Neither source was switched.");
        }finally{
            Say("MergeProgress","");
            panel.IsEnabled=true;
            B("MergeBackup").IsEnabled=B("MergeFind").IsEnabled=B("MergePreview").IsEnabled=B("MergeTrial").IsEnabled=B("MergePublish").IsEnabled=true;
        }
    }
    async Task ChangeDrive(bool clean){
        string folder=clean?null:Choose();
        string receipt=driveCleanup;
        if(clean){
            if(receipt=="" || driveOffline || !Confirm("Permanently remove the verified copies of your iPhone backups and media from this PC?\n\nVault will recheck both copies first. You will need the drive for media and future backups. Verify an independent recovery copy before continuing. This does not check OneDrive.\n\nKeep connected   "+Path.GetDirectoryName(drivePath)))return;
        }else if(folder==null || !Confirm("Copy iPhone backups and original media into a new private folder on this drive?\n\n"+folder+"\n\nUse a dedicated, unsynced NTFS or exFAT drive. Keep it plugged in. After verification, Vault will use it for future backups and media. Existing copies will stay on this PC until you choose to free space."))return;
        driveWorking=true;
        Say("DriveResult","Keep Vault running and the drive connected.");
        try{
            var result=await Api("storage/external",new {action=clean?"cleanup":"copy",folder=folder,confirm=clean?(object)receipt:true});
            Say("DriveResult",S(result,"summary"));
            await UsbStatus();
        }catch(Exception ex){Say("DriveResult",ex.Message);}
        finally{driveWorking=false;}
    }
    void BindArchive(){
        Click("DriveChoose",()=>ChangeDrive(false));
        Click("DriveClean",()=>ChangeDrive(true));
        B("BrowseFirst").Click+=(s,e)=>SetMergeFolder("MergeFirst");
        B("BrowseSecond").Click+=(s,e)=>SetMergeFolder("MergeSecond");
        Get<ComboBox>("MergeFirst").SelectionChanged+=(s,e)=>ResetMerge();
        Get<ComboBox>("MergeSecond").SelectionChanged+=(s,e)=>ResetMerge();
        Click("MergeBackup",()=>MergeAction("backup"));
        Click("MergeFind",()=>MergeAction("find"));
        Click("MergePreview",()=>MergeAction("preview"));
        Click("MergeTrial",()=>MergeAction("trial"));
        Click("MergePublish",()=>MergeAction("publish"));
        Click("DirectUpload",()=>UploadAction("direct"));
        Click("StopUpload",()=>UploadAction("pause"));
        Click("ResumeUpload",()=>UploadAction("resume"));
        Click("FolderUpload",()=>UploadAction("folder"));
        string reviewedFolder="";
        Click("SpaceReview",async()=>{
            Get<StackPanel>("SpaceGuide").Visibility=Visibility.Collapsed;
            Flag("SpaceVerified").IsChecked=false;
            reviewedFolder="";
            Say("SpaceReport","Checking file sizes… Large libraries can take several minutes.");
            try {
                var result=await Api("storage/space",new {});
                Say("SpaceReport",S(result,"summary"));
                reviewedFolder=S(result,"eligible");
                if(!String.IsNullOrEmpty(reviewedFolder)) Get<StackPanel>("SpaceGuide").Visibility=Visibility.Visible;
            } catch(Exception error){Say("SpaceReport",error.Message);}
        });
        Click("SpaceOpen",async()=>{
            if(Flag("SpaceVerified").IsChecked!=true || String.IsNullOrEmpty(reviewedFolder)){
                MessageBox.Show(Window,"Verify the media online first and check the confirmation box.","OneDrive");
                return;
            }
            Flag("SpaceVerified").IsChecked=false;
            await Api("storage/space",new {verified=reviewedFolder});
        });
        Click("SaveReader",async()=>{
            try {
                CheckScope();
                Say("ReaderNotice","Saving…");
                await Api("reader/preferences",new {pc_name=Box("ReaderName").Text.Trim(),time_zone=Get<ComboBox>("ReaderZone").Text.Trim()});
                Say("ReaderNotice","Saved. Folder sync will refresh the readable files.");
                nextSync=DateTime.UtcNow;
            }catch(Exception error){Say("ReaderNotice",error.Message);}
        });
        Click("Reload",async()=>{await Archive();Say("FolderWarning","");});
        Click("Conflicts",ReviewConflicts);
        Click("Share",()=>Share(false));
        Click("Unshare",()=>Share(true));
        Click("OpenBackupFiles",()=>OpenStorageFolder("usb_staging"));
        Click("OpenVaultFiles",()=>OpenStorageFolder("data_dir"));
        Click("OpenLocal",()=>OpenStorageFolder("data_dir"));
        Click("OpenReadable",async()=>{
            CheckScope();
            Say("FolderWarning","");
            try{await OpenStorageFolder("readable_chats");}
            catch(Exception ex){Say("FolderWarning",ex.Message);}
        });
        Click("OpenShared",()=>OpenStorageFolder("cloud_sync_dir"));
        Click("ReviewScope",()=>{ReviewPrivacy();return Task.FromResult(0);});
        Click("SyncNow",async()=>{
            if(manualSync || autoRunning || folderRunning)return;
            Say("FolderWarning","");
            try{
                CheckScope();
                manualSync=true;
                FolderControls();
                Say("FolderStage","Checking the sync folder…");
                Say("FolderCounts","");
                var result=await Api("sync/now",new {expected_filter=scope});
                await LoadChats();
                if(chat!=null)await Page("latest");
                await Archive(true);
                Say("FolderWarning",S(result,"ai_archive_warning"));
            }catch(Exception ex){
                Say("FolderWarning",ex.Message);
                Say("FolderStage","Sync needs attention");
            }finally{
                manualSync=false;
                FolderControls();
                nextSync=DateTime.UtcNow.AddMinutes(5);
            }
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
            Say("FolderWarning","");
            nextSync=DateTime.UtcNow;
            Get<TextBlock>("Mode").BringIntoView();
            Say("Status","Privacy settings saved. "+S(result,"sync_ai_warning"));
        });
        Click("Voice",()=>ProcessFiles("voice"));
        Click("Docs",()=>ProcessFiles("document"));
        Click("StopVoice",async()=>{await Api("enrich/cancel",new {});});
    }
}
}
