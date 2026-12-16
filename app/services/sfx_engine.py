"""Cinema Sound Design Engine v2: 18 Timed Foley/Action SFX + 12 Spatial Ambience Beds.

Generates and caches stereo procedural SFX (`storage/sfx/{key}.mp3`) and Ambience beds
(`storage/ambience/{key}.mp3`) via FFmpeg `lavfi`, auto-detects matching room/environment
atmosphere from Location Bible + script cues, and mixes clean 3-stem scene audio
(Dialogue + Voice-Ducked Ambience + Timed Action SFX) without degrading video (`-c:v copy`).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.config import settings

# ---------------------------------------------------------------------------
# 1. SPATIAL AMBIENCE BEDS (12 Stereo 16-second Loopable Atmosphere Tracks)
# ---------------------------------------------------------------------------
AMBIENCE_CATALOG: dict[str, dict[str, str]] = {
    "auto": {
        "label_th": "อัตโนมัติตามสถานที่ & บท (Auto Location)",
        "label_en": "Auto (From Location Bible & Script)",
        "src": "",
        "af": "",
    },
    "none": {
        "label_th": "ไม่ใส่เสียงบรรยากาศ (ปิด)",
        "label_en": "None (Off)",
        "src": "",
        "af": "",
    },
    "dungeon_cave": {
        "label_th": "วิหารโบราณ / ถ้ำดันเจี้ยนมืด",
        "label_en": "Ancient Temple / Dark Dungeon Cavern",
        "src": "anoisesrc=color=brown:sample_rate=44100:duration=16:amplitude=0.34",
        "af": (
            "lowpass=f=240,highpass=f=32,"
            "aecho=0.8:0.86:380|540:0.36|0.28,"
            "stereotools=mlev=0.9:slev=1.25,"
            "afade=t=in:st=0:d=1.2,afade=t=out:st=14.6:d=1.4"
        ),
    },
    "rain_storm": {
        "label_th": "สายฝนตกพรำ & ลมกลางคืน",
        "label_en": "Night Rain & Wet Street Wind",
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=16:amplitude=0.32",
        "af": (
            "bandpass=f=2100:width_type=q:w=0.75,lowpass=f=5400,"
            "stereotools=slev=1.3,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "city_night": {
        "label_th": "ดาดฟ้าตึกสูง / เมืองยามค่ำคืน",
        "label_en": "High-Rise Rooftop / Bangkok Night City",
        "src": "anoisesrc=color=brown:sample_rate=44100:duration=16:amplitude=0.28",
        "af": (
            "bandpass=f=180:width_type=q:w=0.65,lowpass=f=900,"
            "aecho=0.7:0.75:210:0.2,"
            "stereotools=slev=1.25,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "luxury_hall": {
        "label_th": "เพนต์เฮาส์หรู / ห้องโถงคฤหาสน์",
        "label_en": "Luxury Penthouse / Grand Mansion Hall",
        "src": "anoisesrc=color=brown:sample_rate=44100:duration=16:amplitude=0.16",
        "af": (
            "bandpass=f=145:width_type=q:w=0.9,lowpass=f=420,"
            "aecho=0.8:0.82:290:0.25,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "office_guild": {
        "label_th": "สำนักงาน / สมาคมฮันเตอร์ / ห้องประชุม",
        "label_en": "Modern Office / Hunter Guild Command",
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=16:amplitude=0.15",
        "af": (
            "bandpass=f=240:width_type=q:w=1.1,lowpass=f=680,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "hospital_ward": {
        "label_th": "ห้องพยาบาล / ห้องฉุกเฉิน (ชีพจรเบาๆ)",
        "label_en": "Hospital Room / ICU Monitor Ambience",
        "src": (
            "aevalsrc='"
            "0.04*sin(2*PI*120*t)"
            "+0.11*sin(2*PI*1046.5*t)*exp(-24*mod(t,1.25))"
            "':s=44100:d=16.0"
        ),
        "af": "lowpass=f=2400,aecho=0.7:0.75:140:0.18,afade=t=in:st=0:d=0.8,afade=t=out:st=14.8:d=1.2",
    },
    "cafe_lounge": {
        "label_th": "คาเฟ่ / ร้านอาหารหรู / งานเลี้ยง",
        "label_en": "Cafe / Upscale Lounge / Banquet",
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=16:amplitude=0.22",
        "af": (
            "bandpass=f=480:width_type=q:w=0.85,lowpass=f=1600,"
            "aecho=0.8:0.8:165|240:0.26|0.20,"
            "stereotools=slev=1.3,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "wind_rooftop": {
        "label_th": "ลมแรงพัดโหมบนยอดตึก / หน้าผา",
        "label_en": "Strong Rooftop / Cliffside Wind Gusts",
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=16:amplitude=0.34",
        "af": (
            "bandpass=f=520:width_type=q:w=1.3,lowpass=f=1500,"
            "apulsator=mode=sine:hz=0.18:amount=0.55,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "fire_battlefield": {
        "label_th": "เปลวไฟลุกไหม้ / สมรภูมิรบเดือด",
        "label_en": "Burning Battlefield / Fire & Embers",
        "src": "anoisesrc=color=brown:sample_rate=44100:duration=16:amplitude=0.38",
        "af": (
            "bandpass=f=340:width_type=q:w=0.7,lowpass=f=2200,"
            "apulsator=mode=sine:hz=0.35:amount=0.3,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "forest_night": {
        "label_th": "ป่ายามค่ำคืน / เสียงลมและแมลงกลางคืน",
        "label_en": "Night Forest / Breeze & Crickets",
        "src": (
            "aevalsrc="
            "0.08*sin(2*PI*4150*t)*(0.5+0.5*sin(2*PI*7.5*t))*(0.5+0.5*sin(2*PI*0.4*t))"
            "+0.05*sin(2*PI*185*t)*(0.6+0.4*sin(2*PI*0.22*t))"
            ":s=44100:d=16.0"
        ),
        "af": "aecho=0.8:0.82:190:0.25,afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2",
    },
    "arena_crowd": {
        "label_th": "สนามประลอง / โถงชุมนุมฮันเตอร์",
        "label_en": "Battle Arena / Grand Hall Murmur",
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=16:amplitude=0.26",
        "af": (
            "bandpass=f=360:width_type=q:w=0.7,lowpass=f=1400,"
            "aecho=0.85:0.88:340|510:0.34|0.25,"
            "afade=t=in:st=0:d=1.0,afade=t=out:st=14.8:d=1.2"
        ),
    },
    "dark_drone": {
        "label_th": "บรรยากาศกดดันลึกลับ (Dark Sub-Drone)",
        "label_en": "Suspenseful Dark Sub-Atmosphere",
        "src": (
            "aevalsrc="
            "0.22*sin(2*PI*46*t)*(0.65+0.35*sin(2*PI*0.24*t))"
            "+0.14*sin(2*PI*69*t)+0.08*sin(2*PI*92.5*t)*(0.5+0.5*sin(2*PI*0.4*t))"
            ":s=44100:d=16.0"
        ),
        "af": "lowpass=f=280,aecho=0.8:0.85:360:0.35,afade=t=in:st=0:d=1.2,afade=t=out:st=14.6:d=1.4",
    },
}

# ---------------------------------------------------------------------------
# 2. CINEMA SOUND EFFECTS CATALOG (18 Timed One-Shot & Paced Presets)
# ---------------------------------------------------------------------------
SFX_CATALOG: dict[str, dict[str, Any]] = {
    "auto": {
        "label_th": "ตรวจจับอัตโนมัติจากบทพูด & แอ็กชัน",
        "label_en": "Auto-Detect from Script & Action",
        "group": "meta",
        "mode": "oneshot",
        "offset": 0.35,
        "src": "",
        "af": "",
    },
    "none": {
        "label_th": "ไม่ใส่เสียงเอฟเฟกต์ (ปิด)",
        "label_en": "None (Off)",
        "group": "meta",
        "mode": "oneshot",
        "offset": 0.0,
        "src": "",
        "af": "",
    },
    # --- Action / Hunter / System ---
    "system_chime": {
        "label_th": "เสียงระบบเควสต์ / หน้าต่างโฮโลแกรม (System Alert)",
        "label_en": "Holographic System Alert / Level-Up Chime",
        "group": "action",
        "mode": "oneshot",
        "offset": 0.45,
        "src": (
            "aevalsrc='"
            "0.36*sin(2*PI*1046.5*t)*exp(-3.8*t)"
            "+0.30*sin(2*PI*1568*max(0,t-0.09))*exp(-3.4*max(0,t-0.09))*gte(t,0.09)"
            "+0.24*sin(2*PI*2093*max(0,t-0.18))*exp(-2.8*max(0,t-0.18))*gte(t,0.18)"
            "':s=44100:d=2.4"
        ),
        "af": "aecho=0.8:0.85:140|260:0.32|0.22,stereotools=slev=1.35,afade=t=out:st=1.7:d=0.7",
    },
    "mana_surge": {
        "label_th": "พลังมานา / ออร่าราชันย์เงาปะทุ",
        "label_en": "Shadow Mana Surge / Supernatural Aura",
        "group": "action",
        "mode": "oneshot",
        "offset": 0.30,
        "src": (
            "aevalsrc="
            "0.48*sin(2*PI*(52+38*t)*t)*exp(-0.75*t)"
            "+0.26*sin(2*PI*(104+76*t)*t)*exp(-0.9*t)"
            "+0.14*sin(2*PI*440*t)*(0.5+0.5*sin(2*PI*11*t))*exp(-1.1*t)"
            ":s=44100:d=3.2"
        ),
        "af": "lowpass=f=1800,aecho=0.8:0.85:220:0.35,afade=t=in:st=0:d=0.12,afade=t=out:st=2.1:d=1.1",
    },
    "sword_slash": {
        "label_th": "คมดาบ / กริชฟันอากาศปะทะเหล็ก",
        "label_en": "Blade Draw & Metallic Sword Slash",
        "group": "action",
        "mode": "oneshot",
        "offset": 0.40,
        "src": (
            "aevalsrc="
            "0.52*(random(0)-0.5)*exp(-14*t)"
            "+0.32*sin(2*PI*2480*t)*exp(-4.5*t)"
            "+0.22*sin(2*PI*3720*t)*exp(-6.2*t)"
            ":s=44100:d=1.6"
        ),
        "af": "highpass=f=620,aecho=0.75:0.8:95:0.28,afade=t=out:st=0.9:d=0.7",
    },
    "heavy_impact": {
        "label_th": "แรงกระแทกหนัก / ระเบิดพลังทุบพื้น",
        "label_en": "Cinematic Sub-Bass Heavy Impact",
        "group": "action",
        "mode": "oneshot",
        "offset": 0.35,
        "src": (
            "aevalsrc="
            "0.72*sin(2*PI*(42+65*exp(-12*t))*t)*exp(-1.9*t)"
            "+0.38*(random(1)-0.5)*exp(-9*t)"
            ":s=44100:d=2.8"
        ),
        "af": "lowpass=f=950,aecho=0.8:0.84:240:0.38,afade=t=out:st=1.5:d=1.3",
    },
    "glass_shatter": {
        "label_th": "กระจกแตก / บาเรียคริสตัลร้าว",
        "label_en": "Glass / Crystal Barrier Shatter",
        "group": "action",
        "mode": "oneshot",
        "offset": 0.45,
        "src": (
            "aevalsrc='"
            "0.55*(random(2)-0.5)*exp(-8.5*t)"
            "+0.25*sin(2*PI*3320*t)*exp(-7*t)"
            "+0.20*sin(2*PI*4980*t)*exp(-9*mod(t,0.19))*exp(-2.2*t)"
            "':s=44100:d=2.0"
        ),
        "af": "highpass=f=900,aecho=0.75:0.8:110:0.26,afade=t=out:st=1.1:d=0.9",
    },
    # --- Drama / Revenge / Suspense ---
    "tension_hit": {
        "label_th": "เสียงกระแทกดราม่าเปิดปม (Cinema Braaam)",
        "label_en": "Dramatic Reveal Hit (Cinema Braaam)",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.25,
        "src": (
            "aevalsrc="
            "0.68*sin(2*PI*48*t)*exp(-1.7*t)"
            "+0.32*sin(2*PI*96*t)*exp(-2.1*t)"
            "+0.24*sin(2*PI*311*t)*exp(-2.9*t)"
            ":s=44100:d=3.2"
        ),
        "af": "lowpass=f=1200,aecho=0.8:0.82:210:0.38,afade=t=out:st=1.7:d=1.5",
    },
    "tension_riser": {
        "label_th": "เสียงบิลด์อารมณ์ระทึกก่อนหักมุม (Suspense Riser)",
        "label_en": "Cliffhanger Suspense Riser",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.50,
        "src": (
            "aevalsrc="
            "0.34*sin(2*PI*(65+42*t)*t)*(t/3.8)"
            "+0.22*(random(3)-0.5)*(t/3.8)"
            ":s=44100:d=3.8"
        ),
        "af": "bandpass=f=720:width_type=q:w=0.9,aecho=0.8:0.85:180:0.32,afade=t=in:st=0:d=0.5,afade=t=out:st=3.3:d=0.5",
    },
    "slap_hit": {
        "label_th": "เสียงตบหน้า / ปะทะเฉียบพลัน",
        "label_en": "Sharp Slap / Strike Impact",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.45,
        "src": (
            "aevalsrc="
            "0.75*(random(4)-0.5)*exp(-32*t)"
            "+0.48*sin(2*PI*175*t)*exp(-24*t)"
            ":s=44100:d=1.2"
        ),
        "af": "bandpass=f=1450:width_type=q:w=0.7,aecho=0.7:0.75:85:0.22,afade=t=out:st=0.5:d=0.7",
    },
    "heartbeat": {
        "label_th": "เสียงหัวใจเต้นระทึก / บาดเจ็บหนัก",
        "label_en": "Intense Heartbeat Pulse",
        "group": "drama",
        "mode": "loop",
        "offset": 0.0,
        "src": (
            "aevalsrc='"
            "0.72*sin(2*PI*54*t)*(exp(-24*mod(t,0.86))+0.62*exp(-27*mod(t+0.61,0.86)))"
            "':s=44100:d=6.88"
        ),
        "af": "lowpass=f=155,afade=t=in:st=0:d=0.25,afade=t=out:st=6.38:d=0.5",
    },
    "flashback_whoosh": {
        "label_th": "เสียงย้อนเวลา / แฟลชแบ็กความทรงจำ",
        "label_en": "Time-Rewind / Flashback Warp",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.20,
        "src": (
            "aevalsrc='"
            "0.38*(random(5)-0.5)*sin(PI*min(1,t/1.4))"
            "+0.26*sin(2*PI*(792-180*t)*t)*exp(-1.4*t)"
            "+0.18*sin(2*PI*1056*t)*exp(-2.1*t)"
            "':s=44100:d=2.6"
        ),
        "af": "bandpass=f=1100:width_type=q:w=0.8,aecho=0.8:0.85:190|310:0.35|0.24,afade=t=in:st=0:d=0.18,afade=t=out:st=1.6:d=1.0",
    },
    # --- Foley / Environment ---
    "thunder_strike": {
        "label_th": "เสียงฟ้าผ่าและฟ้าร้องคำราม",
        "label_en": "Lightning Crack & Rolling Thunder",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.30,
        "src": "anoisesrc=color=brown:sample_rate=44100:duration=4.5:amplitude=0.78",
        "af": "lowpass=f=220,aecho=0.82:0.86:260|420:0.44|0.30,afade=t=in:st=0:d=0.08,afade=t=out:st=2.3:d=2.2",
    },
    "door_slam": {
        "label_th": "เสียงเปิด-ปิดประตูกระแทกในห้องโถง",
        "label_en": "Heavy Door Slam / Knock",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.35,
        "src": "aevalsrc=0.78*sin(2*PI*105*t)*exp(-14*t)+0.42*sin(2*PI*235*t)*exp(-22*t):s=44100:d=1.6",
        "af": "lowpass=f=480,aecho=0.72:0.76:105:0.25,afade=t=out:st=0.6:d=1.0",
    },
    "footsteps": {
        "label_th": "เสียงฝีเท้าก้าวเดินในโถงเงียบ",
        "label_en": "Echoing Footsteps in Corridor",
        "group": "foley",
        "mode": "loop",
        "offset": 0.0,
        "src": (
            "aevalsrc='"
            "0.46*(random(6)-0.5)*exp(-34*mod(t,0.58))"
            "+0.34*sin(2*PI*140*t)*exp(-28*mod(t,0.58))"
            "':s=44100:d=4.64"
        ),
        "af": "bandpass=f=520:width_type=q:w=0.8,aecho=0.75:0.78:135:0.26,afade=t=in:st=0:d=0.2,afade=t=out:st=4.2:d=0.44",
    },
    "phone_ring": {
        "label_th": "เสียงโทรศัพท์ / แจ้งเตือนข้อความด่วน",
        "label_en": "Smartphone Alert / Incoming Call",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.40,
        "src": (
            "aevalsrc='"
            "0.32*(sin(2*PI*880*t)+0.7*sin(2*PI*1320*t))*exp(-6*mod(t,0.32))*lt(t,1.28)"
            "':s=44100:d=1.8"
        ),
        "af": "lowpass=f=3200,aecho=0.6:0.65:80:0.18,afade=t=out:st=1.2:d=0.6",
    },
    "car_brake": {
        "label_th": "เสียงรถเบรกกะทันหัน / เครื่องยนต์",
        "label_en": "Sudden Car Brake / Luxury SUV Arrival",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.30,
        "src": (
            "aevalsrc="
            "0.34*sin(2*PI*(1550-220*t)*t)*exp(-1.5*t)"
            "+0.36*sin(2*PI*(82-18*t)*t)*exp(-1.1*t)"
            ":s=44100:d=2.4"
        ),
        "af": "lowpass=f=2400,aecho=0.7:0.75:120:0.2,afade=t=in:st=0:d=0.1,afade=t=out:st=1.5:d=0.9",
    },
    "camera_shutter": {
        "label_th": "เสียงรัวชัตเตอร์นักข่าว / แฟลชงานแถลงข่าว",
        "label_en": "Press Conference Camera Shutters",
        "group": "foley",
        "mode": "loop",
        "offset": 0.0,
        "src": "aevalsrc='0.48*(random(7)-0.5)*exp(-48*mod(t,0.24))':s=44100:d=3.84",
        "af": "bandpass=f=2600:width_type=q:w=1.0,aecho=0.65:0.7:90:0.18",
    },
    "whoosh": {
        "label_th": "เสียงพุ่งตัวรวดเร็ว / กล้องสวิง",
        "label_en": "Fast Action Whoosh / Whip-Pan",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.35,
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=1.6:amplitude=0.55",
        "af": "bandpass=f=920:width_type=q:w=1.2,afade=t=in:st=0:d=0.32,afade=t=out:st=0.75:d=0.85",
    },
    "crowd_gasp": {
        "label_th": "เสียงผู้คนฮือฮาตกตะลึงในงาน",
        "label_en": "Shocked Crowd Gasp / Murmur Swell",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.50,
        "src": "anoisesrc=color=pink:sample_rate=44100:duration=2.4:amplitude=0.42",
        "af": "bandpass=f=780:width_type=q:w=0.95,aecho=0.8:0.84:180:0.3,afade=t=in:st=0:d=0.25,afade=t=out:st=1.2:d=1.2",
    },
    "heels_marble": {
        "label_th": "เสียงส้นสูงเดินบนพื้นหินอ่อนหรู",
        "label_en": "Stiletto Heels on Luxury Marble Floor",
        "group": "foley",
        "mode": "loop",
        "offset": 0.0,
        "src": "aevalsrc='0.52*(random(3)-0.5)*exp(-62*mod(t,0.52))+0.24*sin(2*PI*1850*t)*exp(-48*mod(t,0.52))':s=44100:d=3.64",
        "af": "bandpass=f=2200:width_type=q:w=1.2,aecho=0.75:0.78:95|190:0.26|0.14",
    },
    "champagne_clink": {
        "label_th": "เสียงชนแก้วแชมเปญคริสตัล",
        "label_en": "Crystal Champagne Glass Clink",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.45,
        "src": "aevalsrc='0.36*sin(2*PI*2420*t)*exp(-4.2*t)+0.28*sin(2*PI*3680*t)*exp(-5.4*t)+0.18*sin(2*PI*5120*t)*exp(-7.0*t)':s=44100:d=1.9",
        "af": "highpass=f=1200,aecho=0.78:0.82:85:0.25,afade=t=out:st=1.2:d=0.7",
    },
    "contract_slap": {
        "label_th": "เสียงวาง/ตบแฟ้มสัญญาลงโต๊ะ",
        "label_en": "Contract Folder Slam on Boardroom Table",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.35,
        "src": "aevalsrc='0.65*sin(2*PI*(135-45*t)*t)*exp(-14*t)+0.42*(random(5)-0.5)*exp(-28*t)':s=44100:d=0.9",
        "af": "lowpass=f=3200,aecho=0.65:0.7:75:0.18,afade=t=out:st=0.45:d=0.45",
    },
    "gavel_auction": {
        "label_th": "เสียงเคาะค้อนประมูล / ปิดมติบอร์ด",
        "label_en": "VIP Auction / Boardroom Gavel Knock",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.40,
        "src": "aevalsrc='0.58*sin(2*PI*420*t)*exp(-24*mod(t,0.42))+0.35*(random(9)-0.5)*exp(-38*mod(t,0.42))':s=44100:d=1.26",
        "af": "bandpass=f=680:width_type=q:w=1.1,aecho=0.75:0.8:110:0.24",
    },
    "stock_alert_ping": {
        "label_th": "เสียงแจ้งเตือนหุ้น / ข้อความด่วนมือถือ",
        "label_en": "Modern Smartphone Stock / Urgent Ping",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.25,
        "src": "aevalsrc='0.34*sin(2*PI*1175*t)*exp(-9*t)+0.32*sin(2*PI*1568*max(0,t-0.14))*exp(-7*max(0,t-0.14))*gte(t,0.14)':s=44100:d=1.1",
        "af": "highpass=f=700,aecho=0.65:0.7:60:0.15,afade=t=out:st=0.7:d=0.4",
    },
    "romantic_swell": {
        "label_th": "เสียงโรแมนติกอุ่นๆ (ฉากเลิฟซีน)",
        "label_en": "Warm Romantic Love-Scene Shimmer Swell",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.20,
        "src": "aevalsrc='0.22*sin(2*PI*261.6*t)+0.18*sin(2*PI*329.6*t)+0.16*sin(2*PI*392.0*t)+0.12*sin(2*PI*493.9*t)':s=44100:d=3.6",
        "af": "lowpass=f=1800,aecho=0.82:0.88:180|320:0.35|0.22,afade=t=in:st=0:d=1.1,afade=t=out:st=2.2:d=1.4",
    },
    "dramatic_sting": {
        "label_th": "เสียงเบสหักมุมแบบละครสั้น ReelShort",
        "label_en": "Modern Short-Drama Plot-Twist Sub Sting",
        "group": "drama",
        "mode": "oneshot",
        "offset": 0.30,
        "src": "aevalsrc='0.55*sin(2*PI*(78-24*t)*t)*exp(-1.6*t)+0.22*sin(2*PI*311*t)*exp(-2.8*t)':s=44100:d=2.4",
        "af": "lowpass=f=1400,aecho=0.8:0.85:160:0.28,afade=t=out:st=1.4:d=1.0",
    },
    "luxury_door_latch": {
        "label_th": "เสียงเปิด-ปิดประตูห้องสวีตหรู",
        "label_en": "Luxury Penthouse / Villa Suite Door Latch",
        "group": "foley",
        "mode": "oneshot",
        "offset": 0.20,
        "src": "aevalsrc='0.48*(random(4)-0.5)*exp(-55*t)+0.34*sin(2*PI*320*max(0,t-0.18))*exp(-26*max(0,t-0.18))*gte(t,0.18)':s=44100:d=0.9",
        "af": "bandpass=f=1100:width_type=q:w=1.0,aecho=0.68:0.72:70:0.16",
    },
}

# Backward-compat alias for any external callers referencing SFX_RECIPES
SFX_RECIPES: dict[str, tuple[str, str]] = {
    k: (str(v["src"]), str(v["af"]))
    for k, v in SFX_CATALOG.items()
    if v.get("src")
}
# Legacy key alias ("door" -> "door_slam", "thunder" -> "thunder_strike", "rain" -> "thunder_strike")
_LEGACY_SFX_ALIAS = {
    "door": "door_slam",
    "thunder": "thunder_strike",
    "rain": "thunder_strike",
}

# ---------------------------------------------------------------------------
# 3. SMART SCRIPT & LOCATION AUTO-DETECTION RULES
# ---------------------------------------------------------------------------
_AMBIENCE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("dungeon_cave", re.compile(r"(วิหาร|ดันเจี้ยน|ถ้ำ|แท่นบูชา|รูปปั้นหิน|ใต้ดิน|ประตูมิติ|\bdungeon\b|\btemple\b|\bcavern\b|\bobsidian\b|\baltar\b|\bruins\b)", re.I)),
    ("rain_storm", re.compile(r"(ฝนตก|สายฝน|เปียกฝน|กลางฝน|พายุฝน|\brain\b|\brainy\b|\bdownpour\b|\brain-soaked\b)", re.I)),
    ("hospital_ward", re.compile(r"(โรงพยาบาล|ห้องฉุกเฉิน|ห้องผู้ป่วย|ไอซียู|เตียงคนไข้|\bhospital\b|\bward\b|\bicu\b|\bclinic\b|\bmedical\b)", re.I)),
    ("fire_battlefield", re.compile(r"(เพลิงไหม้|เปลวไฟ|ไฟลุก|ซากปรักหักพัง|สมรภูมิ|\bfire\b|\bflames\b|\bburning\b|\bbattlefield\b|\bembers\b)", re.I)),
    ("arena_crowd", re.compile(r"(สนามประลอง|ลานประลอง|เวทีประมูล|หอประชุมใหญ่|\barena\b|\bstadium\b|\bauction hall\b|\bcolosseum\b)", re.I)),
    ("wind_rooftop", re.compile(r"(ยอดตึก|ขอบดาดฟ้า|หน้าผา|ลมแรง|\brooftop edge\b|\bcliff\b|\bstrong wind\b|\bwindswept\b)", re.I)),
    ("cafe_lounge", re.compile(r"(คาเฟ่|ร้านกาแฟ|ร้านอาหาร|งานเลี้ยง|แชมเปญ|บาร์|\bcafe\b|\brestaurant\b|\bbanquet\b|\bgala\b|\blounge\b|\bballroom\b)", re.I)),
    ("office_guild", re.compile(r"(สมาคมฮันเตอร์|กิลด์|ห้องประชุม|สำนักงาน|ออฟฟิศ|ศูนย์บัญชาการ|\bguild\b|\boffice\b|\bboardroom\b|\bheadquarters\b|\bcommand center\b)", re.I)),
    ("luxury_hall", re.compile(r"(เพนต์เฮาส์|คฤหาสน์|ห้องโถงหรู|คอนโดหรู|ห้องทำงานประธาน|\bpenthouse\b|\bmansion\b|\bluxury\b|\bchandelier\b|\bmarble\b)", re.I)),
    ("forest_night", re.compile(r"(ป่า|พงไพร|ต้นไม้ทึบ|\bforest\b|\bwoods\b|\bjungle\b)", re.I)),
    ("city_night", re.compile(r"(ดาดฟ้า|กรุงเทพ|ถนน|ตึกระฟ้า|เมือง|ยามค่ำคืน|\bcity\b|\bskyline\b|\bstreet\b|\bbangkok\b|\bneon\b|\brooftop\b)", re.I)),
]

_SFX_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("system_chime", re.compile(r"(ระบบราชันย์|หน้าต่างระบบ|โฮโลแกรม|เควสต์|เลเวลอัป|แจ้งเตือนระบบ|\bsystem window\b|\bhologram\b|\bholographic\b|\bquest\b|\blevel up\b)", re.I)),
    ("flashback_whoosh", re.compile(r"(ย้อนเวลา|ย้อนอดีต|5 ปีก่อน|ห้าปีก่อน|เกิดใหม่|ความทรงจำในอนาคต|\btime rewind\b|\bflashback\b|\breborn\b|\b5 years ago\b)", re.I)),
    ("sword_slash", re.compile(r"(คมดาบ|กริช|ชักดาบ|ฟาดดาบ|ฟัน|อาวุธเงา|\bsword\b|\bdagger\b|\bblade\b|\bslash\b|\bsheath\b)", re.I)),
    ("mana_surge", re.compile(r"(มานา|ออร่าพลัง|ออร่าสีม่วง|ดวงตาเรืองแสง|พลังเงา|ปลุกพลัง|กองทัพเงา|อัญเชิญ|\bmana\b|\b(?:supernatural|magic|magical|shadow|dark)\s+aura\b|\bglowing\s+eyes\b|\bviolet-blue\b|\bshadow monarch\b|\bsummon\b)", re.I)),
    ("slap_hit", re.compile(r"(ตบหน้า|ตบฉาด|ต่อยหน้า|\bslap\b|\bpunch\b)", re.I)),
    ("glass_shatter", re.compile(r"(แก้วแตก|กระจกแตก|คริสตัลแตก|บาเรียแตก|\bshatter\b|\bglass break\b|\bcracked glass\b)", re.I)),
    ("heavy_impact", re.compile(r"(ระเบิด|ทุบพื้น|กระแทกพื้น|ชนสนั่น|ถล่ม|\bexplosion\b|\bshockwave\b|\bsmash\b|\bground slam\b|\bheavy impact\b)", re.I)),
    ("thunder_strike", re.compile(r"(ฟ้าผ่า|ฟ้าร้อง|สายฟ้าฟาด|\bthunder\b|\blightning\b)", re.I)),
    ("champagne_clink", re.compile(r"(แชมเปญ|ชนแก้ว|ไวน์|ดินเนอร์|บอลรูม|งานเลี้ยง|\bchampagne\b|\bwine glass\b|\btoast\b|\bballroom\b|\bgala\b)", re.I)),
    ("contract_slap", re.compile(r"(เซ็นสัญญา|สัญญา|แฟ้มเอกสาร|หมายศาล|ใบมอบฉันทะ|ใบหย่า|พินัยกรรม|\bcontract\b|\bdecree\b|\bdivorce\b|\bproxy\b|\btakeover\b)", re.I)),
    ("gavel_auction", re.compile(r"(ประมูล|ป้ายประมูล|บอร์ดผู้ถือหุ้น|ปลดจากตำแหน่ง|\bauction\b|\bbidding\b|\bgavel\b|\bboardroom\b)", re.I)),
    ("stock_alert_ping", re.compile(r"(หุ้น|ดิ่งฟลอร์|ซิลลิ่ง|อายัดบัญชี|แจ้งเตือน|ข้อความด่วน|ธนาคารสวิส|\bstock\b|\btrading\b|\bmarket\b|\balert\b|\bswiss bank\b)", re.I)),
    ("romantic_swell", re.compile(r"(จูบ|โอบเอว|แต่งงาน|แหวนเพชร|คืนหวาน|แสงเทียน|เลิฟซีน|รักคุณ|ระยะห่าง|\bkiss\b|\bembrace\b|\bcandlelit\b|\blove scene\b|\bproposal\b|\bdiamond ring\b)", re.I)),
    ("heels_marble", re.compile(r"(ส้นสูง|เดินเข้ามา|โถงหินอ่อน|ล็อบบี้|ทางเดินวิลล่า|\bstiletto\b|\bheels\b|\bcorridor\b|\bmarble\b|\blobby\b)", re.I)),
    ("dramatic_sting", re.compile(r"(ไม่จริง|เป็นไปไม่ได้|ความจริงคือ|แฉ|หลักฐาน|หักหลัง|ทรยศ|ล้างแค้น|\bshocked\b|\bplot twist\b|\bbetray\b|\brevenge\b|\bsecret\b)", re.I)),
    ("luxury_door_latch", re.compile(r"(เปิดประตู|เข้าห้อง|ห้องนอน|ห้องสวีต|\bdoorway\b|\bbedroom\b|\bsuite\b)", re.I)),
    ("camera_shutter", re.compile(r"(นักข่าว|แถลงข่าว|แฟลชกล้อง|ชัตเตอร์|\bpaparazzi\b|\bpress conference\b|\bcamera flash\b|\bshutter\b)", re.I)),
    ("car_brake", re.compile(r"(เบรกรถ|รถหรูจอด|ซูเปอร์คาร์|รถพุ่ง|\bcar brake\b|\btire screech\b|\blimousine\b|\bsuv pulls\b)", re.I)),
    ("phone_ring", re.compile(r"(เสียงโทรศัพท์|มือถือดัง|ข้อความเข้า|สายเรียกเข้า|\bphone ring\b|\bsmartphone\b|\bnotification\b)", re.I)),
    ("door_slam", re.compile(r"(กระแทกประตู|เปิดประตู|เคาะประตู|ปิดประตู|\bdoor slam\b|\bdoor opens\b|\bknock\b)", re.I)),
    ("crowd_gasp", re.compile(r"(ฮือฮา|ตกตะลึงทั้งงาน|ซุบซิบ|\bcrowd gasp\b|\bshocked crowd\b|\baudience gasps\b)", re.I)),
    ("heartbeat", re.compile(r"(หอบหายใจ|แผลนี้ลึก|เลือดไหล|หัวใจเต้น|ใจสั่น|บาดเจ็บสาหัส|\bheartbeat\b|\bbleeding\b|\bheavy breathing\b|\bwounded\b|\bpulse\b)", re.I)),
    ("tension_riser", re.compile(r"(ก่อนที่บอสจะตื่น|นับถอยหลัง|กำลังจะเริ่ม|ระวัง|\bcountdown\b|\bawakens\b|\bapproaching\b|\bcliffhanger\b)", re.I)),
    ("tension_hit", re.compile(r"(หักหลัง|ทรยศ|ล้างแค้น|ฆ่า|ตายซะ|คุกเข่า|\bbetray\b|\brevenge\b|\bkneel\b|\bdramatic reveal\b)", re.I)),
    ("footsteps", re.compile(r"(ก้าวเดินช้าๆ|เดินเข้ามา|เสียงฝีเท้า|\bfootsteps\b|\bwalks slowly\b|\bstepping forward\b)", re.I)),
    ("whoosh", re.compile(r"(พุ่งตัว|หลบ|หันขวับ|เคลื่อนที่พริบตา|\bdash\b|\bdodge\b|\bwhip pan\b|\bwhoosh\b)", re.I)),
]


def detect_scene_ambience(
    dialogue: str = "",
    visual_prompt: str = "",
    location_context: str = "",
) -> str:
    """Auto-detect the best matching continuous stereo Ambience bed for a scene."""
    loc_first = f"{location_context or ''}".strip()
    if loc_first:
        for amb_key, pattern in _AMBIENCE_RULES:
            if pattern.search(loc_first):
                return amb_key
    haystack = f"{location_context or ''} {visual_prompt or ''} {dialogue or ''}".strip()
    for amb_key, pattern in _AMBIENCE_RULES:
        if pattern.search(haystack):
            return amb_key
    # Subtle cinematic room/atmosphere fallback so dialogue pauses never drop to dead digital silence
    if re.search(r"(มืด|เงา|อันตราย|แค้น|\bdark\b|\bshadow\b|\btense\b|\bnight\b)", haystack, re.I):
        return "dark_drone"
    return "luxury_hall"


def detect_scene_sfx_cues(
    dialogue: str = "",
    visual_prompt: str = "",
    shot_plan_text: str = "",
    max_cues: int = 2,
) -> list[str]:
    """Detect up to `max_cues` distinct procedural SFX cues matching the scene's action & dialogue."""
    haystack = f"{dialogue or ''} {visual_prompt or ''} {shot_plan_text or ''}".strip()
    if not haystack:
        return []
    found: list[str] = []
    for sfx_key, pattern in _SFX_RULES:
        if pattern.search(haystack) and sfx_key not in found:
            found.append(sfx_key)
            if len(found) >= max_cues:
                break
    return found


def detect_scene_sfx(dialogue: str, visual_prompt: str) -> str | None:
    """Backward-compatible helper returning the primary SFX cue (or None)."""
    cues = detect_scene_sfx_cues(dialogue, visual_prompt, max_cues=1)
    return cues[0] if cues else None


_HEAVY_STINGS = frozenset({"dramatic_sting", "tension_hit", "tension_riser", "heavy_impact"})
_QUIET_DIALOGUE_RE = re.compile(r"(อบอุ่น|อ่อนโยน|ปลอบ|ถามเบา|ยิ้มเบา|นิ่งเงียบ|สนทนา|whisper|gentle|softly|calm)", re.I)


def recommend_scene_sound_design(
    *,
    dialogue: str = "",
    visual_prompt: str = "",
    location_context: str = "",
    camera_movement: str = "",
    scene_order: int = 1,
) -> dict[str, Any]:
    """Production-grade context-aware sound designer with cinematic restraint.
    Adds SFX ONLY where a clear physical action, reveal, or dramatic pivot warrants it;
    keeps quiet conversational scenes clean (`sfx1='none'`) so impacts hit harder.
    """
    amb = detect_scene_ambience(dialogue, visual_prompt, location_context)
    # Tighter haystack focused on actual dialogue & scene action (avoid triggering SFX on generic location adjectives like "marble")
    action_text = f"{dialogue or ''} {visual_prompt or ''}"
    found: list[str] = []
    for sfx_key, pattern in _SFX_RULES:
        if pattern.search(action_text):
            # Avoid stacking redundant generic ambience words as SFX
            if sfx_key == "heels_marble" and not re.search(r"(ส้นสูง|เดินเข้ามา|ก้าวเข้า|stiletto|heels|walks in)", action_text, re.I):
                continue
            if sfx_key == "luxury_door_latch" and not re.search(r"(เปิดประตู|ปิดประตู|ก้าวเข้าห้อง|doorway|opens door)", action_text, re.I):
                continue
            if sfx_key == "champagne_clink" and not re.search(r"(ชนแก้ว|ยกแก้ว|เทแชมเปญ|toast|clink|raises glass)", action_text, re.I):
                continue
            # Never stack two heavy stings in one short scene
            if sfx_key in _HEAVY_STINGS and any(x in _HEAVY_STINGS for x in found):
                continue
            found.append(sfx_key)
            if len(found) >= 2:
                break

    # Restraint: on quiet/calm dialogue scenes without physical hits, skip generic stings
    is_quiet = bool(_QUIET_DIALOGUE_RE.search(dialogue or ""))
    if is_quiet:
        found = [k for k in found if k not in _HEAVY_STINGS]

    sfx1 = found[0] if len(found) >= 1 else "none"
    sfx2 = found[1] if len(found) >= 2 else "none"

    # Calibrate volumes by environment & intimacy
    if amb in ("rain_storm", "wind_rooftop", "fire_battlefield"):
        amb_vol = 0.18
    elif amb in ("cafe_lounge", "arena_crowd", "city_night"):
        amb_vol = 0.14
    elif is_quiet:
        amb_vol = 0.08
    else:
        amb_vol = 0.12

    if sfx1 == "none":
        sfx_vol = 0.0
    elif sfx1 in ("romantic_swell", "stock_alert_ping", "phone_ring"):
        sfx_vol = 0.18
    elif sfx1 in ("slap_hit", "glass_shatter", "thunder_strike", "heavy_impact", "contract_slap"):
        sfx_vol = 0.28
    else:
        sfx_vol = 0.22

    # Scene 1 hook boost: slight presence lift so the opening 3 seconds grab attention
    if scene_order == 1 and sfx1 != "none":
        sfx_vol = min(0.32, round(sfx_vol + 0.04, 2))

    return {
        "ambience": amb,
        "sfx1": sfx1,
        "sfx2": sfx2,
        "amb_vol": round(amb_vol, 2),
        "sfx_vol": round(sfx_vol, 2),
    }


# ---------------------------------------------------------------------------
# 4. PER-EPISODE / PER-SCENE SOUND DESIGN METADATA PERSISTENCE
# ---------------------------------------------------------------------------
def _sound_design_file(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / "sound_design.json"


def load_episode_sound_design(series_id: int, episode_id: int) -> dict[int, dict[str, Any]]:
    """Return `{scene_id: {ambience, sfx1, sfx2, sfx_vol, amb_vol}}` overrides for an episode."""
    p = _sound_design_file(series_id, episode_id)
    out: dict[int, dict[str, Any]] = {}
    if not p.is_file():
        return out
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        scenes = (raw.get("scenes") if isinstance(raw, dict) else None) or {}
        for k, v in scenes.items():
            if str(k).isdigit() and isinstance(v, dict):
                out[int(k)] = {
                    "ambience": str(v.get("ambience") or "auto").lower(),
                    "sfx1": str(v.get("sfx1") or "auto").lower(),
                    "sfx2": str(v.get("sfx2") or "none").lower(),
                    "sfx_vol": round(max(0.0, min(0.6, float(v.get("sfx_vol", 0.22)))), 2),
                    "amb_vol": round(max(0.0, min(0.5, float(v.get("amb_vol", 0.14)))), 2),
                }
    except Exception:
        pass
    return out


def save_scene_sound_design(
    series_id: int,
    episode_id: int,
    scene_id: int,
    *,
    ambience: str = "auto",
    sfx1: str = "auto",
    sfx2: str = "none",
    sfx_vol: float = 0.22,
    amb_vol: float = 0.14,
) -> dict[str, Any]:
    cur = load_episode_sound_design(series_id, episode_id)
    amb_k = str(ambience or "auto").lower()
    if amb_k not in AMBIENCE_CATALOG:
        amb_k = "auto"
    s1_k = _LEGACY_SFX_ALIAS.get(str(sfx1 or "auto").lower(), str(sfx1 or "auto").lower())
    if s1_k not in SFX_CATALOG:
        s1_k = "auto"
    s2_k = _LEGACY_SFX_ALIAS.get(str(sfx2 or "none").lower(), str(sfx2 or "none").lower())
    if s2_k not in SFX_CATALOG or s2_k == "auto":
        s2_k = "none"
    entry = {
        "ambience": amb_k,
        "sfx1": s1_k,
        "sfx2": s2_k,
        "sfx_vol": round(max(0.0, min(0.6, float(sfx_vol))), 2),
        "amb_vol": round(max(0.0, min(0.5, float(amb_vol))), 2),
    }
    cur[int(scene_id)] = entry
    p = _sound_design_file(series_id, episode_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    serializable = {"scenes": {str(k): v for k, v in cur.items()}}
    p.write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding="utf-8")
    return entry


def resolve_scene_soundscape(
    *,
    dialogue: str = "",
    visual_prompt: str = "",
    location_context: str = "",
    shot_plan_text: str = "",
    episode_audio_cfg: dict[str, Any] | None = None,
    scene_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective `{ambience, sfx_cues, amb_vol, sfx_vol}` for a scene."""
    acfg = episode_audio_cfg or {}
    ov = scene_override or {}

    amb_enabled = bool(acfg.get("ambience_enabled", True))
    sfx_enabled = bool(acfg.get("sfx_enabled", True))
    ep_default_amb = str(acfg.get("default_ambience") or "auto").lower()

    amb_choice = str(ov.get("ambience") or ep_default_amb or "auto").lower()
    if not amb_enabled or amb_choice == "none":
        eff_amb = "none"
    elif amb_choice == "auto":
        eff_amb = detect_scene_ambience(dialogue, visual_prompt, location_context)
    else:
        eff_amb = amb_choice if amb_choice in AMBIENCE_CATALOG else detect_scene_ambience(dialogue, visual_prompt, location_context)

    s1_choice = str(ov.get("sfx1") or "auto").lower()
    s2_choice = str(ov.get("sfx2") or "none").lower()
    cues: list[str] = []
    if sfx_enabled and s1_choice != "none":
        if s1_choice == "auto":
            auto_cues = detect_scene_sfx_cues(dialogue, visual_prompt, shot_plan_text, max_cues=2)
            cues.extend(auto_cues)
        elif s1_choice in SFX_CATALOG and SFX_CATALOG[s1_choice].get("src"):
            cues.append(s1_choice)
        if s2_choice not in ("none", "auto") and s2_choice in SFX_CATALOG and SFX_CATALOG[s2_choice].get("src") and s2_choice not in cues:
            if len(cues) >= 2:
                cues[1] = s2_choice
            else:
                cues.append(s2_choice)

    amb_vol = float(ov.get("amb_vol", acfg.get("ambience_volume", 0.14)))
    sfx_vol = float(ov.get("sfx_vol", acfg.get("sfx_volume", 0.22)))
    return {
        "ambience": eff_amb,
        "ambience_label_th": AMBIENCE_CATALOG.get(eff_amb, {}).get("label_th", ""),
        "ambience_label_en": AMBIENCE_CATALOG.get(eff_amb, {}).get("label_en", ""),
        "sfx_cues": cues[:2],
        "sfx_labels_th": [SFX_CATALOG[c]["label_th"] for c in cues[:2] if c in SFX_CATALOG],
        "sfx_labels_en": [SFX_CATALOG[c]["label_en"] for c in cues[:2] if c in SFX_CATALOG],
        "amb_vol": round(max(0.0, min(0.5, amb_vol)), 2),
        "sfx_vol": round(max(0.0, min(0.6, sfx_vol)), 2),
    }


# ---------------------------------------------------------------------------
# 5. TRACK GENERATION & SINGLE-PASS 3-STEM CINEMA SOUNDSCAPE MIXER
# ---------------------------------------------------------------------------
def _render_lavfi_mp3(src_expr: str, af_expr: str, out_path: Path) -> Path | None:
    if not src_expr:
        return None
    if out_path.is_file() and out_path.stat().st_size > 1000:
        return out_path
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.mp3")
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-f", "lavfi",
                "-i", src_expr,
                "-af", af_expr,
                "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "160k",
                str(tmp),
            ],
            check=True,
            capture_output=True,
            timeout=35,
        )
        if tmp.is_file() and tmp.stat().st_size > 800:
            shutil.move(str(tmp), str(out_path))
            return out_path
    except Exception:
        tmp.unlink(missing_ok=True)
    return None


def ensure_sfx_track(sfx_name: str) -> Path | None:
    """Generate and cache a procedural SFX MP3 under `storage/sfx/{key}.mp3`."""
    key = _LEGACY_SFX_ALIAS.get(str(sfx_name or "").strip().lower(), str(sfx_name or "").strip().lower())
    spec = SFX_CATALOG.get(key)
    if not spec or not spec.get("src"):
        return None
    out = settings.storage_path / "sfx" / f"{key}.mp3"
    return _render_lavfi_mp3(str(spec["src"]), str(spec["af"]), out)


def ensure_ambience_track(ambience_name: str) -> Path | None:
    """Generate and cache a 16s stereo Ambience bed MP3 under `storage/ambience/{key}.mp3`."""
    key = str(ambience_name or "").strip().lower()
    spec = AMBIENCE_CATALOG.get(key)
    if not spec or not spec.get("src"):
        return None
    out = settings.storage_path / "ambience" / f"{key}.mp3"
    return _render_lavfi_mp3(str(spec["src"]), str(spec["af"]), out)


def mix_scene_soundscape(
    video_source: Path,
    voice_path: Path | None,
    destination: Path,
    *,
    ambience_key: str = "none",
    sfx_cues: list[str] | None = None,
    ambience_volume: float = 0.14,
    sfx_volume: float = 0.22,
    voice_gain_db: float = 0.0,
) -> tuple[bool, str]:
    """Single-pass 3-Stem Cinema Audio Mixer:
    Combines clean `video_source` picture + clean `voice_path` speech + voice-ducked stereo `ambience`
    + timed `sfx_cues` (one-shot `adelay` or continuous loop) into `destination` without re-encoding video
    whenever `voice_len <= video_len` (`-c:v copy`, < 1s per scene!).
    """
    from app.services.ffmpeg_composer import _run, ffmpeg_path, has_audio, mix_voice, probe_duration

    if not video_source.is_file():
        return False, "ไม่พบไฟล์ภาพต้นฉบับของฉากนี้"

    destination.parent.mkdir(parents=True, exist_ok=True)
    has_vo = bool(voice_path and voice_path.is_file() and voice_path.stat().st_size > 100)
    amb_path = ensure_ambience_track(ambience_key) if (ambience_key and ambience_key not in ("none", "auto") and ambience_volume > 0.005) else None

    valid_sfx: list[tuple[str, Path, dict[str, Any]]] = []
    if sfx_cues and sfx_volume > 0.005:
        for cue in sfx_cues[:2]:
            ck = _LEGACY_SFX_ALIAS.get(str(cue).lower(), str(cue).lower())
            sp = ensure_sfx_track(ck)
            if sp is not None and ck in SFX_CATALOG:
                valid_sfx.append((ck, sp, SFX_CATALOG[ck]))

    # Fast path if neither ambience nor SFX is active: delegate to standard mix_voice
    same_path = video_source.resolve() == destination.resolve()
    if amb_path is None and not valid_sfx:
        if not has_vo and same_path:
            return True, "ใช้เสียงเดิมของคลิป"
        tmp_vo = destination.with_suffix(".vo_only.mp4")
        try:
            mix_voice(video_source, voice_path if has_vo else None, tmp_vo)
            if tmp_vo.is_file():
                shutil.move(str(tmp_vo), str(destination))
        except Exception:
            tmp_vo.unlink(missing_ok=True)
            raise
        return True, "ผสมเสียงพากย์เรียบร้อย"

    vid_dur = max(0.5, probe_duration(video_source))
    vo_dur = probe_duration(voice_path) if has_vo else 0.0
    target_dur = max(vid_dur, vo_dur + 0.15 if vo_dur > vid_dur + 0.05 else vid_dur)
    gap = vo_dur - vid_dur

    inputs: list[str] = ["-i", str(video_source)]
    idx_vo: int | None = None
    idx_amb: int | None = None
    idx_sfx_list: list[tuple[int, str, dict[str, Any]]] = []
    next_idx = 1

    if has_vo and voice_path is not None:
        inputs += ["-i", str(voice_path)]
        idx_vo = next_idx
        next_idx += 1
    elif has_audio(video_source):
        # Note: if caller didn't supply a separate voice_path, preserve existing audio stream [0:a]
        idx_vo = 0

    if amb_path is not None:
        inputs += ["-i", str(amb_path)]
        idx_amb = next_idx
        next_idx += 1

    for ck, sp, spec in valid_sfx:
        inputs += ["-i", str(sp)]
        idx_sfx_list.append((next_idx, ck, spec))
        next_idx += 1

    fc_parts: list[str] = []
    mix_labels: list[str] = []

    # Stem 1: Clean Dialogue Voiceover (highpass 75Hz removes rumble + optional gain + pad to target_dur)
    if idx_vo is not None:
        gain_filter = f",volume={voice_gain_db:+.1f}dB" if abs(voice_gain_db) > 1e-3 else ""
        fc_parts.append(
            f"[{idx_vo}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"highpass=f=75{gain_filter},apad,atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS[vo_raw]"
        )
        if idx_amb is not None:
            fc_parts.append("[vo_raw]asplit=2[vo_main][vo_sc]")
            mix_labels.append("[vo_main]")
        else:
            mix_labels.append("[vo_raw]")

    # Stem 2: Continuous Stereo Ambience Bed (gently sidechain-ducked under voice so pauses breathe naturally!)
    if idx_amb is not None:
        amb_in_d = min(0.45, target_dur * 0.25)
        amb_out_d = min(0.85, target_dur * 0.40)
        amb_fade_out = max(0.0, target_dur - amb_out_d)
        fc_parts.append(
            f"[{idx_amb}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"aloop=loop=-1:size=2000000000,atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS,"
            f"volume={max(0.02, min(0.5, ambience_volume)):.3f},"
            f"afade=t=in:st=0:d={amb_in_d:.2f},afade=t=out:st={amb_fade_out:.3f}:d={amb_out_d:.2f}[amb_raw]"
        )
        if idx_vo is not None:
            fc_parts.append(
                "[amb_raw][vo_sc]sidechaincompress=threshold=0.045:ratio=3.5:attack=45:release=380[amb_out]"
            )
            mix_labels.append("[amb_out]")
        else:
            mix_labels.append("[amb_raw]")

    # Stem 3: Timed One-Shot & Paced SFX Cues
    for cue_pos, (in_idx, ck, spec) in enumerate(idx_sfx_list):
        lbl = f"sfx{cue_pos}"
        s_vol = max(0.03, min(0.6, sfx_volume * (0.88 if cue_pos > 0 else 1.0)))
        if spec.get("mode") == "loop":
            s_in_d = min(0.25, target_dur * 0.20)
            s_out_d = min(0.65, target_dur * 0.35)
            s_fade = max(0.0, target_dur - s_out_d)
            fc_parts.append(
                f"[{in_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"aloop=loop=-1:size=2000000000,atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS,"
                f"volume={s_vol:.3f},afade=t=in:st=0:d={s_in_d:.2f},afade=t=out:st={s_fade:.3f}:d={s_out_d:.2f}[{lbl}]"
            )
        else:
            # Position cue 1 near opening beat (~0.35s) and cue 2 near mid-scene beat (~45% duration)
            base_off = float(spec.get("offset", 0.35))
            delay_s = base_off if cue_pos == 0 else min(max(1.6, target_dur * 0.46), max(0.6, target_dur - 1.8))
            delay_ms = max(0, int(round(delay_s * 1000)))
            fc_parts.append(
                f"[{in_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"volume={s_vol:.3f},adelay={delay_ms}|{delay_ms},"
                f"apad,atrim=0:{target_dur:.3f},asetpts=PTS-STARTPTS[{lbl}]"
            )
        mix_labels.append(f"[{lbl}]")

    if len(mix_labels) == 1:
        fc_parts.append(f"{mix_labels[0]}loudnorm=I=-14:TP=-1.5:LRA=9,alimiter=limit=0.95[aout]")
    else:
        # FFmpeg 4.4.2-compatible unity-gain mix + Broadcast -14 LUFS loudness mastering on every scene clip!
        n_in = len(mix_labels)
        fc_parts.append(
            f"{''.join(mix_labels)}amix=inputs={n_in}:duration=first:dropout_transition=0,"
            f"volume={n_in:.1f},loudnorm=I=-14:TP=-1.5:LRA=9,alimiter=limit=0.95[aout]"
        )

    tmp = destination.with_suffix(".scape.tmp.mp4")
    tmp.unlink(missing_ok=True)
    cmd = [ffmpeg_path(), "-y", *inputs, "-filter_complex", ";".join(fc_parts), "-map", "0:v:0", "-map", "[aout]"]
    if gap > 0.05:
        cmd += [
            "-vf", f"tpad=stop_mode=clone:stop_duration={gap + 0.15:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        ]
    else:
        cmd += ["-c:v", "copy"]
    cmd += [
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
        "-t", f"{target_dur:.3f}",
        "-movflags", "+faststart",
        str(tmp),
    ]
    try:
        _run(cmd)
        if tmp.is_file() and tmp.stat().st_size > 1000:
            shutil.move(str(tmp), str(destination))
            tags: list[str] = []
            if amb_path is not None:
                tags.append(f"amb:{ambience_key}")
            if valid_sfx:
                tags.append(f"sfx:{'+'.join(ck for ck, _, _ in valid_sfx)}")
            return True, " · ".join(tags)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        # Safe fallback so scene render never fails even on unusual audio stream edge cases
        if not same_path:
            mix_voice(video_source, voice_path if has_vo else None, destination)
        return False, f"soundscape fallback ({exc.__class__.__name__})"
    return False, "soundscape empty"


def mix_sfx_into_clip(clip_path: Path, sfx_name: str, volume: float = 0.22) -> bool:
    """Backward-compatible wrapper around `mix_scene_soundscape`."""
    ok, _ = mix_scene_soundscape(
        video_source=clip_path,
        voice_path=None,
        destination=clip_path,
        ambience_key="none",
        sfx_cues=[sfx_name],
        sfx_volume=volume,
    )
    return ok
