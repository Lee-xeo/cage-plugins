using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Automation;
using Map=System.Collections.Generic.Dictionary<string,object>;

namespace ComputerUse {
    internal sealed class PasteText {
        internal readonly string Plain,Html;
        static readonly Regex tags=new Regex(@"<(?:[^>""']|""[^""]*""|'[^']*')*>",RegexOptions.CultureInvariant);
        static readonly string[] allowed={"p","br","strong","b","em","i","s","u","pre","code","ul","ol","li","blockquote","h1","h2","h3","h4","h5","h6","hr","span","div","table","tr","td","th","thead","tbody","a"};
        static string SafeHtml(string input) {
            input=Regex.Replace(input,@"<(script|style|iframe|object|svg|math|template|form)\b[^>]*>[\s\S]*?</\1\s*>","",RegexOptions.IgnoreCase);
            return tags.Replace(input,delegate(Match tag) {
                var name=Regex.Match(tag.Value,@"^<\s*(/?)\s*([A-Za-z][\w-]*)");if(!name.Success)return "";
                string n=name.Groups[2].Value.ToLowerInvariant();if(!allowed.Contains(n))return "";
                if(name.Groups[1].Length!=0)return "</"+n+">";
                if(n=="a") {
                    var link=Regex.Match(tag.Value,@"\shref\s*=\s*(?:""([^""]*)""|'([^']*)'|([^\s>]+))",RegexOptions.IgnoreCase);
                    Uri u;string address=WebUtility.HtmlDecode(String.Concat(link.Groups.Cast<Group>().Skip(1).Select(g=>g.Value)));
                    if(Uri.TryCreate(address,UriKind.Absolute,out u) && (u.Scheme=="http"||u.Scheme=="https"))
                        return "<a href=\""+WebUtility.HtmlEncode(u.AbsoluteUri)+"\">";
                }
                return "<"+n+">";
            });
        }
        static string Inline(string line) {
            string s=WebUtility.HtmlEncode(line);
            s=Regex.Replace(s,@"\[([^\]\n]+)\]\((https?://[^\s)]+)\)","<a href=\"$2\">$1</a>");
            s=Regex.Replace(s,@"\*\*(.+?)\*\*|__(.+?)__","<strong>$1$2</strong>");
            s=Regex.Replace(s,@"(?<!\*)\*([^*]+)\*(?!\*)","<em>$1</em>");
            return Regex.Replace(s,"\u0060([^\u0060]+)\u0060","<code>$1</code>");
        }
        static string Markdown(string words) {
            var html=new StringBuilder();bool code=false;string list=null;
            foreach(string line in words.Replace("\r\n","\n").Split('\n')) {
                if(line.TrimStart().StartsWith(new string((char)96,3))) {
                    if(list!=null){html.Append("</"+list+">");list=null;}
                    html.Append(code?"</code></pre>":"<pre><code>");code=!code;continue;
                }
                if(code){html.Append(WebUtility.HtmlEncode(line)).Append('\n');continue;}
                var item=Regex.Match(line,@"^\s*([-*+]|\d+[.)])\s+(.*)$");
                string now=item.Success?(Char.IsDigit(item.Groups[1].Value[0])?"ol":"ul"):null;
                if(now!=list){if(list!=null)html.Append("</"+list+">");if(now!=null)html.Append("<"+now+">");list=now;}
                if(item.Success){html.Append("<li>"+Inline(item.Groups[2].Value)+"</li>");continue;}
                var heading=Regex.Match(line,@"^(#{1,6})\s+(.*)$");
                string block=heading.Success?"h"+heading.Groups[1].Length:line.StartsWith(">")?"blockquote":"p";
                html.Append("<"+block+">"+Inline(heading.Success?heading.Groups[2].Value:block=="blockquote"?line.Substring(1).TrimStart():line)+"</"+block+">");
            }
            if(code)html.Append("</code></pre>");if(list!=null)html.Append("</"+list+">");return html.ToString();
        }
        internal PasteText(string text,string kind) {
            if(kind=="text"){Plain=text;return;}
            if(kind!="md" && kind!="html")throw new Refused("Format must be text, md or html.");
            Html=SafeHtml(kind=="md"?Markdown(text):text);
            string lines=Regex.Replace(Html,@"<br>|</(?:p|div|li|pre|blockquote|h[1-6]|tr)>","\n",RegexOptions.IgnoreCase);
            Plain=WebUtility.HtmlDecode(tags.Replace(lines,"")).TrimEnd('\n');
        }
        internal byte[] CfHtml() {
            const string header="Version:1.0\r\nStartHTML:{0:D10}\r\nEndHTML:{1:D10}\r\nStartFragment:{2:D10}\r\nEndFragment:{3:D10}\r\n";
            const string prefix="<html><body><!--StartFragment-->",suffix="<!--EndFragment--></body></html>";
            int start=String.Format(CultureInfo.InvariantCulture,header,0,0,0,0).Length;
            int begin=start+prefix.Length,end=begin+Encoding.UTF8.GetByteCount(Html);
            string h=String.Format(CultureInfo.InvariantCulture,header,start,end+suffix.Length,begin,end);
            return Encoding.UTF8.GetBytes(h+prefix+Html+suffix+"\0");
        }
    }

    internal static partial class Board {
        [DllImport("user32")] static extern uint EnumClipboardFormats(uint format);
        [DllImport("user32",CharSet=CharSet.Unicode)] static extern uint RegisterClipboardFormat(string name);
        [DllImport("kernel32")] static extern uint GlobalFlags(IntPtr h);
        static List<KeyValuePair<uint,byte[]>> SaveFormats() {
            var saved=new List<KeyValuePair<uint,byte[]>>();long total=0;
            for(uint fmt=EnumClipboardFormats(0);fmt!=0;fmt=EnumClipboardFormats(fmt)) {
                // These formats use GDI or owner-managed handles, not movable global memory.
                if(fmt==2||fmt==3||fmt==9||fmt==14||(fmt>=0x80 && fmt<0x400))
                    throw new Refused("The current clipboard contains an object that cannot be safely restored.");
                IntPtr block=GetClipboardData(fmt);
                if(block==IntPtr.Zero || GlobalFlags(block)==0x8000)throw new Refused("The current clipboard cannot be saved safely.");
                ulong size=GlobalSize(block).ToUInt64();
                if(size>32*1024*1024 || (total+=(long)size)>32*1024*1024)throw new Refused("The clipboard is too large to save safely.");
                byte[] data=new byte[(int)size];IntPtr p=GlobalLock(block);
                if(p==IntPtr.Zero)throw new Refused("The current clipboard could not be copied.");
                try{Marshal.Copy(p,data,0,data.Length);}finally{GlobalUnlock(block);}
                saved.Add(new KeyValuePair<uint,byte[]>(fmt,data));
            }
            return saved;
        }
        static void RestoreFormats(List<KeyValuePair<uint,byte[]>> saved) {
            Clear();foreach(var item in saved)Put(item.Key,item.Value);
        }
        static string FieldText(UiNode n) {
            if(n==null || n.Element.Current.IsPassword)return null;
            var value=View.Pattern<ValuePattern>(n.Element,ValuePattern.Pattern);
            if(value!=null)return value.Current.Value;
            var text=View.Pattern<TextPattern>(n.Element,TextPattern.Pattern);
            return text==null?null:text.DocumentRange.GetText(32768);
        }
        static bool OwnPaste(uint marker,byte[] expected) {
            if(!IsClipboardFormatAvailable(marker))return false;
            IntPtr block=GetClipboardData(marker);
            if(block==IntPtr.Zero || GlobalSize(block).ToUInt64()<(uint)expected.Length)return false;
            IntPtr p=GlobalLock(block);if(p==IntPtr.Zero)return false;
            try {for(int i=0;i<expected.Length;i++)if(Marshal.ReadByte(p,i)!=expected[i])return false;return true;}
            finally{GlobalUnlock(block);}
        }
        internal static bool WithClipboard(PasteText text,Action deliver) {
            lock(Gate) {
                StopControl.Check();
                List<KeyValuePair<uint,byte[]>> saved;
                uint? mine = null;
                uint marker=RegisterClipboardFormat("Computer Use Paste Transaction");
                if(marker==0)throw new Refused("The clipboard cannot track this paste.");
                byte[] token=Guid.NewGuid().ToByteArray();
                using(new Open()) {
                    saved=SaveFormats();uint html=text.Html==null?0:RegisterClipboardFormat("HTML Format");
                    if(text.Html!=null && html==0)throw new Refused("HTML clipboard format is unavailable.");
                    try {Clear();Put(UnicodeText,Encoding.Unicode.GetBytes(text.Plain+"\0"));if(html!=0)Put(html,text.CfHtml());Put(marker,token);}
                    catch{RestoreFormats(saved);throw;}
                }
                // Closing the publishing clipboard can synthesize other formats and increment
                // the sequence. Reopen and verify ownership before capturing the final number.
                bool restored=false;
                try {
                    using(new Open()) {
                        if(!OwnPaste(marker,token))throw new Refused("The clipboard changed before pasting.");
                        mine=GetClipboardSequenceNumber();
                    }
                    deliver();
                }
                finally {
                    if(!mine.HasValue || mine.Value==GetClipboardSequenceNumber()) {
                        using(new Open()) {
                            if((!mine.HasValue || mine.Value==GetClipboardSequenceNumber()) && OwnPaste(marker,token)) {
                                RestoreFormats(saved);restored=true;
                            }
                        }
                    }
                }
                return restored;
            }
        }
        internal static string Paste(WindowInput input,UiNode n,Map args,bool selected) {
            if(n!=null && n.Element.Current.IsPassword)throw new Refused("Pasting into password fields is unavailable.");
            var text=new PasteText(Actions.Text(args,false,32000),args.Str("format","text"));
            string before=FieldText(n);
            bool started=false,changed=false,restored;
            try {
                restored=WithClipboard(text,delegate {
                    started=true;bool asynchronous=input.Paste(n);
                    if(before!=null)for(int i=0;i<8;i++) {
                        if(FieldText(n)!=before){changed=true;break;}input.Pause(35);
                    } else if(asynchronous)input.Pause(240);
                });
            } catch(Refused failure) {
                StopControl.Check();
                if(!started && n!=null && Actions.TypeValue(n.Element,text.Plain,selected))
                    return "Inserted plain text into the field. "+failure.Message;
                throw;
            }
            return (changed?"The target field changed after pasting.":"Sent the paste request. Check app_state for the result.")+
                (text.Html==null?" Supplied Unicode text.":" Supplied HTML and Unicode text.")+
                (restored?" Restored the clipboard.":" Preserved newly copied clipboard contents.");
        }
    }
}
