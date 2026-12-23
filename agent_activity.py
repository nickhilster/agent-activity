#!/usr/bin/env python3
"""Read-only local headless agent activity spike. No logs, cmdline, env or network."""
from __future__ import annotations
import argparse
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import re
import socket
import time
import subprocess
import tkinter as tk
from tkinter import ttk, font as tkfont
from session_activity import collect_sessions

REFRESH_MS = 3000
SERVICE_PREFIXES = ("muse-", "hermes-", "codex-", "agent-")
KNOWN_LABELS = {
    "muse-a2a-facade.service": ("Muse", "A2A message service"),
    "hermes-gateway.service": ("Hermes", "Messaging gateway"),
    "agent-activity-pilot.service": ("Local", "This monitor"),
}
if pathlib.Path(__file__).with_name("local_activity.py").is_file():
    try:
        from local_activity import LOCAL_PREFIXES, LOCAL_LABELS
        SERVICE_PREFIXES += tuple(LOCAL_PREFIXES)
        KNOWN_LABELS.update(LOCAL_LABELS)
    except ImportError:
        pass
AGENT_NAMES = {"codex": "Codex", "codex-cli": "Codex", "codex-code-mode":"Codex",
               "muse": "Muse", "muse-agent": "Muse", "hermes": "Hermes", "hermes-agent": "Hermes",
               "claude": "Claude", "claude-code": "Claude", "zed": "Zed", "opencode": "OpenCode",
               "gemini": "Gemini"}

def run(*args: str) -> str:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, timeout=4).stdout

def number(value: str, default=0):
    try: return int(value)
    except (TypeError, ValueError): return default

def mib(value: int) -> str:
    return f"{value / 1024**2:,.1f} MB" if value > 0 and value < 2**63 else "—"

def duration(seconds: int) -> str:
    if seconds < 0: return "—"
    if seconds >= 86400: return f"{seconds // 86400}d {(seconds % 86400) // 3600:02d}h"
    if seconds >= 3600: return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 60}m {seconds % 60:02d}s"

def named_service(name: str) -> tuple[str, str]:
    if name in KNOWN_LABELS:
        return KNOWN_LABELS[name]
    prefix = name.split("-", 1)[0]
    return {"muse":"Muse","hermes":"Hermes","codex":"Codex","agent":"Agent"}.get(prefix,"Unassigned"),name.removesuffix(".service").replace("-", " ")

def parse_ps(output: str, uid: int) -> list[dict]:
    rows = []
    for line in output.splitlines():
        fields = line.strip().split(None, 7)
        if len(fields) < 8 or number(fields[0], -1) != uid: continue
        rows.append({"pid":number(fields[1]),"ppid":number(fields[2]),"state":fields[3],
                     "elapsed":number(fields[4],-1),"cpu":fields[5],"rss":number(fields[6])*1024,
                     "name":fields[7]})
    return rows

def parse_blocks(raw: str) -> list[dict]:
    out = []
    for block in raw.strip().split("\n\n"):
        row = dict(line.split("=",1) for line in block.splitlines() if "=" in line)
        if row.get("Id"): out.append(row)
    return out

def collect_services() -> tuple[list[dict],str | None]:
    try:
        raw=run("systemctl","--user","list-units","--type=service","--all","--no-legend","--plain","--no-pager")
        names=[line.split()[0] for line in raw.splitlines() if line.strip() and line.split()[0].startswith(SERVICE_PREFIXES)]
        if not names: return [],None
        props=("Id","MainPID","ActiveState","SubState","ActiveEnterTimestampMonotonic","MemoryCurrent","CPUUsageNSec","TasksCurrent")
        out=run("systemctl","--user","show",*[f"--property={p}" for p in props],*names)
        uptime=time.clock_gettime(time.CLOCK_MONOTONIC)
        services=[]
        for unit in parse_blocks(out):
            label,activity=named_service(unit["Id"])
            start=number(unit.get("ActiveEnterTimestampMonotonic",""))
            elapsed=max(0,int(uptime-start/1000000)) if start else -1
            services.append({"unit":unit["Id"],"agent":label,"activity":activity,
                "status":unit.get("ActiveState","unknown"),"detail":unit.get("SubState","unknown"),"pid":number(unit.get("MainPID","")),
                "elapsed":elapsed,"memory":number(unit.get("MemoryCurrent","")),"cpu_total":number(unit.get("CPUUsageNSec","")),
                "tasks":number(unit.get("TasksCurrent",""))})
        return sorted(services,key=lambda s:(s["status"]!="active",s["agent"],s["unit"])),None
    except (OSError,ValueError,subprocess.SubprocessError):
        return [],"Service information unavailable; process view still works."

def agent_of(row, by_pid, main_owners, service_by_unit, cgroup_lookup):
    """Explicit service cgroup > own recognized executable > ancestor.
    No command line or session activity inference; reparented unmanaged jobs remain unknown.
    """
    seen=set(); current=row
    while current and current["pid"] not in seen:
        pid=current["pid"];seen.add(pid)
        unit=cgroup_lookup(pid)
        if unit in service_by_unit and service_by_unit[unit]["agent"]!="Local":
            return service_by_unit[unit]["agent"],"service group",unit
        if pid in main_owners and main_owners[pid]["agent"]!="Local":
            s=main_owners[pid];return s["agent"],"service group",s["unit"]
        name=current["name"].lower()
        owner=AGENT_NAMES.get(name)
        if owner: return owner,"process" if pid==row["pid"] else "child of agent",f"pid {pid}"
        current=by_pid.get(current["ppid"])
    return None

def cgroup_unit(pid):
    try:
        p=pathlib.Path(f"/proc/{pid}/cgroup")
        for line in p.read_text().splitlines():
            for segment in reversed(line.split(":",2)[-1].split("/")):
                if segment.endswith(".service"): return segment
    except (OSError,UnicodeError):
        pass
    return ""

def collect_windows_rows():
    """Same interactive-session process metadata only; no command lines."""
    script = r"""
$session = (Get-Process -Id $PID).SessionId
$now = Get-Date
$rows = @(Get-CimInstance -Query "SELECT ProcessId,ParentProcessId,Name,CreationDate,WorkingSetSize,KernelModeTime,UserModeTime FROM Win32_Process WHERE SessionId=$session" | ForEach-Object {
    $elapsed = if ($_.CreationDate) { [Math]::Max(1,[int]($now-$_.CreationDate).TotalSeconds) } else { -1 }
    $cpu = if ($elapsed -gt 0) { [Math]::Round(100*([double]$_.KernelModeTime+[double]$_.UserModeTime)/10000000/$elapsed,1) } else { 0 }
    [PSCustomObject]@{pid=[int]$_.ProcessId;ppid=[int]$_.ParentProcessId;name=[IO.Path]::GetFileNameWithoutExtension($_.Name);state='Unknown';elapsed=$elapsed;cpu=[string]$cpu;rss=[long]$_.WorkingSetSize}
})
ConvertTo-Json -InputObject $rows -Compress
"""
    result = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",script],
        check=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,encoding="utf-8",errors="replace",
        timeout=8,creationflags=subprocess.CREATE_NO_WINDOW)
    return json.loads(result.stdout.lstrip("\ufeff"))

def collect() -> dict:
    windows=os.name=="nt"
    services,error=([],"Windows: service grouping unavailable in the pilot.") if windows else collect_services()
    process_error=None
    try: rows=collect_windows_rows() if windows else parse_ps(run("ps","-eo","uid=,pid=,ppid=,stat=,etimes=,pcpu=,rss=,comm="),os.getuid())
    except (OSError,ValueError,subprocess.SubprocessError):
        rows=[];process_error="Process information temporarily unavailable."
    by_pid={r["pid"]:r for r in rows}
    owners={s["pid"]:s for s in services if s["pid"]>0}
    units={s["unit"]:s for s in services}
    cache={}
    def lookup(pid):
        if pid not in cache:cache[pid]="" if windows else cgroup_unit(pid)
        return cache[pid]
    processes=[]
    for row in rows:
        result=agent_of(row,by_pid,owners,units,lookup)
        if result:
            owner,source,group=result
            processes.append({**row,"agent":owner,"evidence":source,"group":group})
    # Only process metrics and names, never cmdline/environ.
    processes.sort(key=lambda r:(r["agent"],r["group"],r["evidence"]=="child of agent",r["pid"]))
    sessions,coverage=collect_sessions(services)
    return {"host":socket.gethostname(),"time":dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "services":services,"processes":processes,"sessions":sessions,"coverage":coverage,"warning":error or process_error}

def self_test():
    raw="1000 10 1 S 23 0.5 100 codex\n1000 11 10 R 4 3.0 200 python3\n1001 12 10 S 3 0.0 10 node\n1000 13 1 S 2 0.0 10 python3\n"
    rows=parse_ps(raw,1000);assert [r["pid"] for r in rows]==[10,11,13]
    by={r["pid"]:r for r in rows}
    assert agent_of(rows[1],by,{}, {},lambda pid:"")==("Codex","child of agent","pid 10")
    assert agent_of(rows[2],by,{}, {},lambda pid:"") is None
    svc={"unit":"muse-a2a-facade.service","agent":"Muse"}
    assert agent_of(rows[2],by,{}, {svc["unit"]:svc},lambda pid:svc["unit"])==("Muse","service group",svc["unit"])
    assert parse_blocks("Id=a.service\nMainPID=3\n\nId=b.service\nMainPID=0\n")[1]["Id"]=="b.service"
    assert duration(3661)=="1h 01m" and mib(1048576)=="1.0 MB"
    print("PASS: process ownership, UID filtering, unknown attribution, service parsing, display formatting.")

class App:
    def __init__(self,root:tk.Tk,smoke=False):
        self.root=root;self.root.title("Agent Activity • Windows" if os.name=="nt" else "Agent Activity • Linux");self.root.geometry("1120x720");self.root.minsize(950,570)
        self.root.configure(bg="#11161c")
        self.executor=concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.closed=False;self.last=None;self.filter=tk.StringVar();self.filter.trace_add("write",lambda *_:self.paint(self.last) if self.last else None)
        self.size="M"
        self.style=style=ttk.Style(root);style.theme_use("clam")
        self.fonts={}
        family=tkfont.nametofont("TkDefaultFont").actual("family")
        for role,weight in (("small","normal"),("body","normal"),("strong","bold"),("title","bold"),("hero","bold")):
            self.fonts[role]=tkfont.Font(root, family=family, size=13, weight=weight)
        self.size_buttons={}
        self.table_widths={}
        self.apply_fonts("M")
        style.configure("Treeview",background="#18222b",fieldbackground="#18222b",foreground="#dfe8ef",rowheight=32,borderwidth=0,font=self.fonts["body"])
        style.configure("Treeview.Heading",background="#25323e",foreground="#b8cad6",borderwidth=0,font=self.fonts["strong"])
        style.map("Treeview",background=[("selected","#244f63")],foreground=[("selected","#f1f6fa")])
        style.configure("TEntry",fieldbackground="#19232e",foreground="#e8f2fa",padding=6)
        style.configure("Vertical.TScrollbar",background="#35434e",troughcolor="#18222b",borderwidth=0)
        top=tk.Frame(root,bg="#11161c");top.pack(fill="x",padx=20,pady=(18,8))
        self.mode="simple"
        choices=tk.Frame(top,bg="#11161c");choices.pack(side="right",anchor="n")
        self.simple_btn=tk.Button(choices,text="Simple",command=lambda:self.set_mode("simple"),bg="#244f63",fg="#e6f5fa",relief="flat",font=self.fonts["strong"],padx=12,pady=5)
        self.simple_btn.pack(side="left",padx=2)
        self.tech_btn=tk.Button(choices,text="Technical",command=lambda:self.set_mode("technical"),bg="#25323e",fg="#b8cad6",relief="flat",font=self.fonts["strong"],padx=12,pady=5)
        self.tech_btn.pack(side="left",padx=2)
        sizes=tk.Frame(choices,bg="#11161c");sizes.pack(side="left",padx=(12,0))
        tk.Label(sizes,text="Text",bg="#11161c",fg="#a8bccc",font=self.fonts["body"]).pack(side="left",padx=(0,4))
        for size in ("S","M","L"):
            button=tk.Button(sizes,text=size,command=lambda x=size:self.set_size(x),bg="#244f63" if size==self.size else "#25323e",fg="#e6f5fa",relief="flat",font=self.fonts["strong"],padx=8,pady=5)
            button.pack(side="left",padx=2)
            self.size_buttons[size]=button
        tag=tk.Frame(top,bg="#11161c");tag.pack(fill="x")
        tk.Label(tag,text="AGENT ACTIVITY",bg="#11161c",fg="#70d6c3",font=self.fonts["strong"]).pack(anchor="w")
        self.head=tk.Label(tag,text="What’s being worked on?",bg="#11161c",fg="#ebf4f9",font=self.fonts["hero"]);self.head.pack(anchor="w")
        self.stats=tk.Label(tag,text="Checking session evidence…",bg="#11161c",fg="#a8bccc",font=self.fonts["body"]);self.stats.pack(anchor="w",pady=(5,2))
        self.provider_status=tk.Label(root,text="Local provider activity: checking…",bg="#11161c",fg="#a8bccc",font=self.fonts["small"],anchor="w",justify="left")
        self.provider_status.pack(fill="x",padx=20,pady=(0,4))
        self.area=tk.Frame(root,bg="#11161c");self.area.pack(fill="both",expand=True)
        self.simple=tk.Frame(self.area,bg="#11161c")
        self.tech=tk.Frame(self.area,bg="#11161c")
        self.simple.pack(fill="both",expand=True)
        self.simple_heading=tk.Label(self.simple,text="Current work",bg="#11161c",fg="#d7e8f0",font=self.fonts["title"])
        self.simple_heading.pack(anchor="w",padx=20,pady=(4,6))
        scrollbox=tk.Frame(self.simple,bg="#11161c");scrollbox.pack(fill="both",expand=True,padx=20)
        self.canvas=tk.Canvas(scrollbox,bg="#11161c",highlightthickness=0)
        bar=ttk.Scrollbar(scrollbox,orient="vertical",command=self.canvas.yview); self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right",fill="y");self.canvas.pack(side="left",fill="both",expand=True)
        self.cards=tk.Frame(self.canvas,bg="#11161c")
        self.card_widgets={};self.section_widgets={};self.card_order=[]
        self.cards_window=self.canvas.create_window((0,0),window=self.cards,anchor="nw")
        self.cards.bind("<Configure>",lambda _e:self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>",self.resize_cards)
        self.canvas.bind_all("<MouseWheel>",self.on_wheel)
        self.canvas.bind_all("<Button-4>",lambda e:self.canvas.yview_scroll(-1,"units") if self.mode=="simple" else None)
        self.canvas.bind_all("<Button-5>",lambda e:self.canvas.yview_scroll(1,"units") if self.mode=="simple" else None)
        self.services=self.table("Named background services (Linux only)" if os.name=="nt" else "Named background services",("agent","activity","status","pid","elapsed","ram","cpu"),
                                 ("Agent","Activity / service","State","PID","Elapsed","RAM","CPU time"),(106,330,130,90,100,100,105),5)
        band=tk.Frame(self.tech,bg="#11161c");band.pack(fill="x",padx=20,pady=(10,2))
        tk.Label(band,text="Agent process groups",bg="#11161c",fg="#d7e8f0",font=self.fonts["title"]).pack(side="left")
        ttk.Entry(band,textvariable=self.filter,width=20,font=self.fonts["body"]).pack(side="right")
        tk.Label(band,text="Filter  ",bg="#11161c",fg="#91a5b3",font=self.fonts["body"]).pack(side="right")
        self.processes=self.table(None,("owner","proc","status","pid","elapsed","cpu","ram","evidence"),
                                  ("Agent","Process","OS state","PID","Elapsed","CPU avg","RSS","Attribution"),(106,205,95,90,100,90,95,150),8,expand=True)
        self.footer=tk.Label(root,text="Read-only • Local machine • Process/service alive ≠ agent task running • 3s refresh",bg="#11161c",fg="#91a5b3",font=self.fonts["body"],anchor="w",justify="left")
        self.footer.pack(side="bottom",fill="x",padx=20,pady=(6,12),before=top)
        root.bind("<Configure>",self.resize_status)
        self.set_size("M")
        root.protocol("WM_DELETE_WINDOW",self.close)
        self.refresh()
        if smoke:
            root.after(550,lambda:self.set_mode("technical"))
            root.after(1000,lambda:self.set_mode("simple"))
            root.after(1600,self.close)

    def resize_status(self,event):
        if event.widget==self.root:
            for label in (self.footer,self.provider_status):
                label.configure(wraplength=max(200,event.width-40))

    def apply_fonts(self,size):
        points={"S":(9,11,11,13,18),"M":(11,13,13,16,22),"L":(14,16,16,20,26)}[size]
        for role,point in zip(("small","body","strong","title","hero"),points):
            self.fonts[role].configure(size=point)

    def set_size(self,size):
        if size not in ("S","M","L"):return
        self.size=size
        self.apply_fonts(size)
        self.style.configure("Treeview",rowheight=self.fonts["body"].metrics("linespace")+14,font=self.fonts["body"])
        self.style.configure("Treeview.Heading",font=self.fonts["strong"])
        for key,button in self.size_buttons.items():
            button.configure(bg="#244f63" if key==size else "#25323e")
        scale={"S":1,"M":1.28,"L":1.55}[size]
        for table,widths in self.table_widths.items():
            for col,w in widths.items():
                table.column(col,width=int(w*scale),minwidth=int(w*scale))
        self.resize_cards()

    def resize_cards(self,event=None):
        width=event.width if event else self.canvas.winfo_width()
        self.canvas.itemconfigure(self.cards_window,width=max(1,width))
        for card,agent,state,title,activity,signal in self.card_widgets.values():
            for widget in (title,activity,signal):
                widget.configure(wraplength=max(200,width-28))

    def table(self,title,cols,headings,widths,height,expand=False):
        panel=tk.Frame(self.tech,bg="#11161c");panel.pack(fill="both" if expand else "x",expand=expand,padx=20,pady=(4,0))
        if title:tk.Label(panel,text=title,bg="#11161c",fg="#d7e8f0",font=self.fonts["title"]).pack(anchor="w",pady=(3,5))
        box=tk.Frame(panel,bg="#18222b");box.pack(fill="both",expand=True)
        table=ttk.Treeview(box,columns=cols,show="headings",height=height,selectmode="browse")
        for col,heading,w in zip(cols,headings,widths):
            table.heading(col,text=heading);table.column(col,width=w,minwidth=min(w,65),stretch=col in ("activity","proc","evidence"))
        self.table_widths[table]=dict(zip(cols,widths))
        horizontal=ttk.Scrollbar(box,orient="horizontal",command=table.xview);table.configure(xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom",fill="x")
        bar=ttk.Scrollbar(box,orient="vertical",command=table.yview);table.configure(yscrollcommand=bar.set)
        bar.pack(side="right",fill="y");table.pack(side="left",fill="both",expand=True)
        table.tag_configure("active",foreground="#84e0b8");table.tag_configure("failed",foreground="#ffaaaa")
        table.tag_configure("muted",foreground="#a4b2bd")
        return table

    def fill(self,table,records):
        desired={iid for iid,_,_ in records}
        for iid in table.get_children():
            if iid not in desired:table.delete(iid)
        for index,(iid,values,tag) in enumerate(records):
            if not table.exists(iid):
                table.insert("",index,iid=iid,values=values,tags=(tag,))
            else:
                old=table.item(iid)
                if tuple(map(str,old["values"]))!=tuple(map(str,values)) or tuple(old["tags"])!=(tag,):
                    table.item(iid,values=values,tags=(tag,))
                if table.index(iid)!=index:table.move(iid,"",index)

    def on_wheel(self,event):
        if self.mode=="simple":
            self.canvas.yview_scroll(-int(event.delta/120) if event.delta else 0,"units")
    def set_mode(self,mode):
        self.mode=mode
        self.simple.pack_forget();self.tech.pack_forget()
        (self.simple if mode=="simple" else self.tech).pack(fill="both",expand=True)
        self.simple_btn.configure(bg="#244f63" if mode=="simple" else "#25323e")
        self.tech_btn.configure(bg="#244f63" if mode=="technical" else "#25323e")
        self.head.configure(text="What’s being worked on?" if mode=="simple" else "What’s alive on this machine?")
        if self.last:self.paint(self.last)
    @staticmethod
    def label_update(widget,**values):
        changed={key:value for key,value in values.items() if str(widget.cget(key))!=str(value)}
        if changed:widget.configure(**changed)

    def card(self,item):
        key=item["key"]
        color={"Working":"#8ce1b8","Waiting":"#e8c381","Check":"#ffaaa8","Recent":"#a7d6e8","Unconfirmed":"#b4b9c7","Ended":"#91a5b3"}.get(item["status"],"#b4b9c7")
        if key not in self.card_widgets:
            card=tk.Frame(self.cards,bg="#18222b",highlightbackground="#293944",highlightthickness=1)
            body=tk.Frame(card,bg="#18222b");body.pack(fill="x",padx=12,pady=8)
            hdr=tk.Frame(body,bg="#18222b");hdr.pack(fill="x")
            agent=tk.Label(hdr,bg="#18222b",fg="#83cdbd",font=self.fonts["strong"]);agent.pack(side="left")
            state=tk.Label(hdr,bg="#18222b",font=self.fonts["strong"]);state.pack(side="right")
            title=tk.Label(body,bg="#18222b",fg="#e9f2f7",font=self.fonts["title"],anchor="w",justify="left",wraplength=max(200,self.canvas.winfo_width()-28));title.pack(fill="x",pady=(3,1))
            activity=tk.Label(body,bg="#18222b",fg="#b7cddd",font=self.fonts["body"],anchor="w",justify="left",wraplength=max(200,self.canvas.winfo_width()-28));activity.pack(fill="x")
            signal=tk.Label(body,bg="#18222b",fg="#91a5b3",font=self.fonts["small"],anchor="w");signal.pack(fill="x",pady=(4,0))
            self.card_widgets[key]=(card,agent,state,title,activity,signal)
        card,agent,state,title,activity,signal=self.card_widgets[key]
        self.label_update(agent,text=item["agent"])
        self.label_update(state,text=item["status"].upper(),fg=color)
        self.label_update(title,text=item["title"])
        self.label_update(activity,text=item["activity"])
        ago=max(0,int(time.time()-item["stamp"]))
        when="just now" if ago<10 else f"{ago}s ago" if ago<60 else f"{ago//60}m ago" if ago<3600 else f"{ago//3600}h ago"
        self.label_update(signal,text=f'Last signal {when} · {item["evidence"]}')
        return card

    def section(self,key,text,empty=False):
        if key not in self.section_widgets:
            self.section_widgets[key]=tk.Label(self.cards,text=text,bg="#11161c",fg="#b3c6d4" if empty else "#d7e8f0",font=self.fonts["body"] if empty else self.fonts["title"],anchor="w")
        return self.section_widgets[key]

    def paint_simple(self,data):
        rows=data.get("sessions",[]);active=[r for r in rows if r["status"]=="Working"];waiting=[r for r in rows if r["status"] in ("Waiting","Check","Recent","Unconfirmed")]
        ended=[r for r in rows if r["status"]=="Ended"][:3]
        self.label_update(self.stats,text=f'{data["host"]}  •  {len(active)} observed working  •  {sum(r["status"]=="Waiting" for r in waiting)} waiting  •  {data["time"][11:19]}')
        order=[]
        def add_rows(records):
            for row in records:order.append((self.card(row),{"fill":"x","pady":(0,8)}))
        if not active:order.append((self.section("empty","No agent session is currently confirmed working.",True),{"fill":"x","pady":(2,10)}))
        add_rows(active)
        if waiting:
            order.append((self.section("waiting","Waiting / recently observed"),{"anchor":"w","pady":(5,8)}))
            add_rows(waiting)
        if ended:
            order.append((self.section("ended","Recent ended sessions"),{"anchor":"w","pady":(5,8)}))
            add_rows(ended)
        visible={w for w,_ in order}
        # Only remove cards that have left the visible list. Static refreshes
        # never unmap, recreate, or repack an existing widget.
        for key,parts in list(self.card_widgets.items()):
            if parts[0] not in visible:
                parts[0].destroy();del self.card_widgets[key]
        for widget in self.section_widgets.values():
            if widget not in visible and widget.winfo_manager():widget.pack_forget()
        desired=[w for w,_ in order]
        if desired!=self.card_order:
            for index,(widget,options) in enumerate(order):
                packed=self.cards.pack_slaves()
                if index<len(packed) and packed[index]==widget:continue
                if index<len(packed):widget.pack(before=packed[index],**options)
                else:widget.pack(**options)
            self.card_order=desired
        self.label_update(self.footer,text="Showing local work and sessions observed in the past hour. Connected-only services are excluded.")
    def paint(self,data):
        if not data:return
        self.label_update(self.provider_status,text="Last seen (local)  •  "+"  |  ".join(data.get("coverage",[])))
        if self.mode=="simple":self.paint_simple(data);return
        svc=data["services"];procs=data["processes"];query=self.filter.get().casefold().strip()
        self.stats.configure(text=f'{data["host"]}  •  {sum(s["status"]=="active" for s in svc)} active named services  •  {len(procs)} attributed processes  •  {data["time"][11:19]}')
        self.fill(self.services,[(s["unit"],(s["agent"],s["activity"],s["detail"].capitalize() if s["status"]=="active" else s["status"].capitalize(),s["pid"] or "—",duration(s["elapsed"]),mib(s["memory"]),duration(s["cpu_total"]//1_000_000_000) if s["cpu_total"] else "—"),"active" if s["status"]=="active" else "failed" if s["status"]=="failed" else "muted") for s in svc])
        states={"R":"Runnable","S":"Sleeping","D":"I/O wait","Z":"Zombie","T":"Stopped","I":"Idle"}
        self.fill(self.processes,[(str(p["pid"]),(p["agent"],p["name"],p["state"] if p["state"]=="Unknown" else states.get(p["state"][0],p["state"]),p["pid"],duration(p["elapsed"]),p["cpu"]+"%",mib(p["rss"]),p["evidence"]),"active" if p["state"].startswith("R") else "muted") for p in procs if not query or query in f'{p["agent"]} {p["name"]} {p["group"]} {p["pid"]}'.casefold()])
        self.footer.configure(text=(data["warning"]+"  •  " if data["warning"] else "")+"Read-only • Local machine • Process/service alive ≠ agent task running • Selective, evidence-based attribution")

    def refresh(self):
        if self.closed:return
        future=self.executor.submit(collect)
        self.root.after(100,lambda:self.poll(future))

    def poll(self,future):
        if self.closed:return
        if not future.done():self.root.after(100,lambda:self.poll(future));return
        try:self.last=future.result();self.paint(self.last)
        except Exception:self.footer.configure(text="Refresh failed; retrying. No process changes made.")
        self.root.after(REFRESH_MS,self.refresh)

    def close(self):
        self.closed=True;self.executor.shutdown(wait=False,cancel_futures=True);self.root.destroy()

def main():
    p=argparse.ArgumentParser();p.add_argument("--snapshot",action="store_true");p.add_argument("--self-test",action="store_true");p.add_argument("--smoke-gui",action="store_true");a=p.parse_args()
    if a.self_test:self_test();return
    if a.snapshot:print(json.dumps(collect(),indent=2));return
    root=tk.Tk();App(root,a.smoke_gui);root.mainloop()
if __name__=="__main__":main()
