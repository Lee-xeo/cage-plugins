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
        [DllImport("user32")] static extern IntPtr GetClipboardOwner();
        [DllImport("user32",EntryPoint="SendMessageTimeoutW")] static extern IntPtr CheckOwner(IntPtr h,uint msg,IntPtr w,IntPtr l,uint flags,uint timeout,out UIntPtr result);
        [DllImport("kernel32")] static extern uint GlobalFlags(IntPtr h);
        [DllImport("gdi32",CharSet=CharSet.Unicode)] static extern IntPtr CopyEnhMetaFile(IntPtr source,string path);
        [DllImport("gdi32")] static extern bool DeleteEnhMetaFile(IntPtr handle);
        [DllImport("gdi32")] static extern uint GetEnhMetaFileBits(IntPtr handle,uint size,byte[] bits);
        [DllImport("gdi32")] static extern IntPtr SetEnhMetaFileBits(uint size,byte[] bits);
        const int ClipboardLimit=32*1024*1024;
        const uint Bitmap=2, Metafile=3, Dib=8, Palette=9, Enhanced=14, DibV5=17;
        internal enum PasteRestore { Restored, Partial, Replaced }

        static byte[] CopyFormat(uint fmt,IntPtr block,long remaining) {
            if(block==IntPtr.Zero)return null;
            if(fmt==Enhanced) {
                var copy=CopyEnhMetaFile(block,null);
                if(copy==IntPtr.Zero)return null;
                try {
                    uint length=GetEnhMetaFileBits(copy,0,null);
                    if(length==0 || length>remaining)return null;
                    var bits=new byte[length];
                    return GetEnhMetaFileBits(copy,length,bits)==length ? bits : null;
                } finally {DeleteEnhMetaFile(copy);}
            }
            if(GlobalFlags(block)==0x8000)return null;
            ulong size=GlobalSize(block).ToUInt64();
            if(size>(ulong)remaining)return null;
            IntPtr p=GlobalLock(block);
            if(p==IntPtr.Zero)return null;
            var bytes=new byte[(int)size];
            try {Marshal.Copy(p,bytes,0,bytes.Length);}
            finally {GlobalUnlock(block);}
            return bytes;
        }
        static List<KeyValuePair<uint,byte[]>> SaveFormats(out bool complete) {
            var saved=new List<KeyValuePair<uint,byte[]>>();long total=0;
            var formats=new List<uint>();
            for(uint fmt=EnumClipboardFormats(0);fmt!=0;fmt=EnumClipboardFormats(fmt))formats.Add(fmt);
            uint bitmapFormat=formats.FirstOrDefault(f=>f==Dib || f==DibV5);
            int unicode=formats.IndexOf(UnicodeText);
            int enhanced=formats.IndexOf(Enhanced);
            var owner=GetClipboardOwner();
            var budget=System.Diagnostics.Stopwatch.StartNew();
            complete=true;
            for(int i=0;i<formats.Count;i++) {
                uint fmt=formats[i];
                if(bitmapFormat!=0 && (fmt==Bitmap || fmt==Palette || ((fmt==Dib || fmt==DibV5) && fmt!=bitmapFormat))) continue;
                if(unicode>=0 && i>unicode && (fmt==1 || fmt==7 || fmt==16)) continue;
                if(enhanced>=0 && i>enhanced && fmt==Metafile)continue;
                if(fmt==Bitmap || fmt==Metafile || fmt==Palette || (fmt>=0x80 && fmt<0x400)) {complete=false;continue;}
                StopControl.Check();
                long remaining=1000-budget.ElapsedMilliseconds;
                UIntPtr result;
                if(remaining<=0 || (owner!=IntPtr.Zero && Native.Pid(owner)!=System.Diagnostics.Process.GetCurrentProcess().Id &&
                    CheckOwner(owner,0,IntPtr.Zero,IntPtr.Zero,3,(uint)remaining,out result)==IntPtr.Zero)) {
                    complete=false;
                    break;
                }
                var data=CopyFormat(fmt,GetClipboardData(fmt),ClipboardLimit-total);
                if(data==null || budget.ElapsedMilliseconds>1000) {complete=false;continue;}
                total+=data.Length;
                saved.Add(new KeyValuePair<uint,byte[]>(fmt,data));
            }
            return saved;
        }
        static bool RestoreFormats(List<KeyValuePair<uint,byte[]>> saved) {
            Clear();
            bool complete=true;
            foreach(var item in saved) {
                if(item.Key==Enhanced) {
                    IntPtr handle=SetEnhMetaFileBits((uint)item.Value.Length,item.Value);
                    if(handle==IntPtr.Zero)complete=false;
                    else if(SetClipboardData(item.Key,handle)==IntPtr.Zero) {
                        DeleteEnhMetaFile(handle);
                        complete=false;
                    }
                } else {
                    try {Put(item.Key,item.Value);}
                    catch(Refused) {complete=false;}
                }
            }
            return complete;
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
        internal static PasteRestore WithClipboard(PasteText text,Action deliver) {
            lock(Gate) {
                StopControl.Check();
                List<KeyValuePair<uint,byte[]>> saved;
                bool complete;
                uint? mine = null;
                uint marker=RegisterClipboardFormat("Computer Use Paste Transaction");
                if(marker==0)throw new Refused("The clipboard cannot track this paste.");
                byte[] token=Guid.NewGuid().ToByteArray();
                using(new Open()) {
                    saved=SaveFormats(out complete);uint html=text.Html==null?0:RegisterClipboardFormat("HTML Format");
                    if(text.Html!=null && html==0)throw new Refused("HTML clipboard format is unavailable.");
                    StopControl.Check();
                    try {Clear();Put(UnicodeText,Encoding.Unicode.GetBytes(text.Plain+"\0"));if(html!=0)Put(html,text.CfHtml());Put(marker,token);}
                    catch{RestoreFormats(saved);throw;}
                }
                // Closing the publishing clipboard can synthesize other formats and increment
                // the sequence. Reopen and verify ownership before capturing the final number.
                PasteRestore restored=PasteRestore.Replaced;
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
                                restored=RestoreFormats(saved) && complete ? PasteRestore.Restored : PasteRestore.Partial;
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
            bool started=false,changed=false;
            PasteRestore restored;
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
                (restored==PasteRestore.Restored?" Restored the clipboard.":
                 restored==PasteRestore.Partial?" Some previous clipboard contents were not restored.":" Preserved newly copied clipboard contents.");
        }
    }
}
