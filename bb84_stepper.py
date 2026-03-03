# bb84_stepper.py
# Lépések: INIT -> PREPARE -> (optional EVE) -> MEASURE -> SIFT -> PARAM_EST -> DECIDE

from dataclasses import dataclass
from typing import List, Optional
import random
import sys
import re

# ====== Színek ======
GREEN = "\033[92m"
RED   = "\033[91m"
CYAN  = "\033[96m"
RESET = "\033[0m"

# ====== Modellek ======

@dataclass
class Config:
    n_qubits: int = 100
    seed: int = 42
    alice_bits_mode: str = "random"      # "random" | "manual"
    alice_bases_mode: str = "random"     # "random" | "manual"
    bob_bases_mode: str = "random"       # "random" | "manual"
    eve_enabled: bool = False
    eve_probability: float = 0.2         # 0..1
    eve_basis_mode: str = "random"       # "random" | "manual" | "Z" | "X"
    sample_fraction: float = 0.2         # paraméterbecslés minta arány
    qber_threshold: float = 0.15         # elfogadás/eldobás küszöb (minta QBER)
    min_key_len: int = 4                 # minimális elfogadható kulcshossz
    channel_noise: float = 0.0001        # csatorna zaj (0..1) - Bob kimeneti bit flip valószínűsége

@dataclass
class State:
    alice_bits: List[int] = None           # 0/1
    alice_bases: List[int] = None          # 0(Z)/1(X)
    bob_bases: List[int] = None
    eve_bases: List[Optional[int]] = None  # Eve bázisai (ahol mért)
    eve_results: List[Optional[int]] = None# Eve mért bitje (ahol mért)
    bob_raw: List[Optional[int]] = None    # Bob mérései
    sift_idx: List[int] = None
    sift_alice: List[int] = None
    sift_bob: List[int] = None
    sampled_idx: List[int] = None
    kept_idx: List[int] = None
    sample_qber: Optional[float] = None
    qber_full: Optional[float] = None
    kept_key: List[int] = None
    noise_flips: int = 0

# ====== Segédfüggvények ======

def bits_to_str(bits: List[Optional[int]]) -> str:
    return ''.join('.' if b is None else str(b) for b in bits)

def bases_to_str(bases: List[Optional[int]]) -> str:
    out = []
    for b in bases:
        if b is None:
            out.append('?')
        else:
            out.append('Z' if b == 0 else 'X')
    return ''.join(out)

def rand_bits(n: int, rng: random.Random) -> List[int]:
    return [rng.randint(0, 1) for _ in range(n)]

def rand_bases(n: int, rng: random.Random) -> List[int]:
    return [rng.randint(0, 1) for _ in range(n)]  # 0=Z, 1=X

def compute_qber(a: List[int], b: List[int]) -> float:
    if not a:
        return 0.0
    errors = sum(1 for x, y in zip(a, b) if x != y)
    return errors / len(a)

def measure(prep_bit: int, prep_basis: int, meas_basis: int, rng: random.Random) -> int:
    if prep_basis == meas_basis:
        return prep_bit
    return rng.randint(0, 1)

def maybe_flip(bit: int, p: float, rng: random.Random) -> int:
    if bit is None:
        return None
    return bit ^ 1 if rng.random() < p else bit

def info(msg: str):
    print(f"{CYAN}{msg}{RESET}")
def ok(msg: str):
    print(f"{GREEN}{msg}{RESET}")
def warn(msg: str):
    print(f"{RED}{msg}{RESET}")

# ====== Protokoll motor ======

class BB84Session:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.rng = random.Random(cfg.seed)
        self.phase = "INIT"
        self.st = State()
        self.eve_manual_pattern: Optional[List[int]] = None  # csak ha eve_basis_mode == "manual"

    # --- fázisok ---

    def prepare(self):
        n = self.cfg.n_qubits
        st = self.st

        # Alice bitek
        if self.cfg.alice_bits_mode == "random":
            st.alice_bits = rand_bits(n, self.rng)
        else:
            st.alice_bits = self._prompt_bits_smart(n,
                "Add meg Alice bitjeit (tetszőlegesen hosszú 0/1, vessző/space is lehet): ")

        # Alice bázisok
        if self.cfg.alice_bases_mode == "random":
            st.alice_bases = rand_bases(n, self.rng)
        else:
            st.alice_bases = self._prompt_bases_smart(n,
                "Add meg Alice bázisait (Z/X, lehet hosszabb, a felesleget levágjuk): ")

        # Bob bázisok (előre rögzítve)
        if self.cfg.bob_bases_mode == "random":
            st.bob_bases = rand_bases(n, self.rng)
        else:
            st.bob_bases = self._prompt_bases_smart(n, "Add meg Bob bázisait (Z/X): ")

        st.eve_bases   = [None] * n
        st.eve_results = [None] * n
        st.bob_raw     = [None] * n

        self.phase = "PREPARED"
        ok("[OK] PREPARE kész --> [3] lépés jön.")

    def eve_decide(self):
        if self.phase not in ("PREPARED", "EVE_READY", "EVE_DONE"):
            warn("[!] Előbb futtasd a PREPARE lépést.")
            return
        if not self.cfg.eve_enabled:
            info("Eve ki van kapcsolva --> [4] lépés jön")
            self.phase = "EVE_DONE"
            return
        # Eve bázisok (ha manuális mód)
        if self.cfg.eve_basis_mode == "manual":
            n = self.cfg.n_qubits
            eve_manual_pattern = self._prompt_bases_smart(
                n, "Add meg Eve bázisait (Z/X): "
            )
        else:
            self.eve_manual_pattern = None

        self.phase = "EVE_READY"
        ok("[OK] EVE konfigurálva --> [4] lépés jön")

    def measure_transmit(self):
        if self.phase not in ("PREPARED", "EVE_READY", "EVE_DONE"):
            warn("[!] Előbb futtasd a PREPARE [2] és EVE [3] lépéseket.")
            return

        st = self.st
        st.noise_flips = 0 
        n = self.cfg.n_qubits
        for i in range(n):
            a_bit   = st.alice_bits[i]
            a_basis = st.alice_bases[i]
            b_basis = st.bob_bases[i]

            if self.cfg.eve_enabled and (self.rng.random() < self.cfg.eve_probability):
                eve_basis = self._select_eve_basis(i)
                st.eve_bases[i] = eve_basis
                eve_out = measure(a_bit, a_basis, eve_basis, self.rng)
                st.eve_results[i] = eve_out
                measured = measure(eve_out, eve_basis, b_basis, self.rng)
            else:
                measured = measure(a_bit, a_basis, b_basis, self.rng)

            before = measured
            after  = maybe_flip(before, self.cfg.channel_noise, self.rng)
            st.bob_raw[i] = after
            if before is not None and after is not None and after != before:
                st.noise_flips += 1

        self.phase = "MEASURED"
        ok("[OK] Bob mérései elkészültek --> [5] lépés jön")

    def sift(self):
        if self.phase != "MEASURED":
            warn("[!] Előbb a MEASURE [4] lépést futtasd.")
            return

        st = self.st
        idx = [i for i, (A, B) in enumerate(zip(st.alice_bases, st.bob_bases)) if A == B]
        st.sift_idx   = idx
        st.sift_alice = [st.alice_bits[i] for i in idx]
        st.sift_bob   = [st.bob_raw[i]   for i in idx]
        st.qber_full  = compute_qber(st.sift_alice, st.sift_bob)
        self.phase = "SIFTED"
        ok(f"[OK] SIFT kész --> [6] lépés jön. Siftelt bitek: {len(idx)}; QBER (teljes sift): {st.qber_full:.3f}")

    def parameter_estimation(self):
        if self.phase != "SIFTED":
            warn("[!] Előbb a SIFT [5] lépést futtasd.")
            return

        st = self.st
        m = len(st.sift_idx) if st.sift_idx else 0
        if m == 0:
            st.sampled_idx = []
            st.kept_idx    = []
            st.sample_qber = 0.0
            self.phase = "PARAM_EST"
            info("[!] Nincs siftelt bit.")
            return

        k = int(round(self.cfg.sample_fraction * m))
        k = max(0, min(k, m))
        sampled_positions = set(self.rng.sample(list(range(m)), k)) if k > 0 else set()
        st.sampled_idx = [st.sift_idx[j] for j in sorted(sampled_positions)]
        st.kept_idx    = [st.sift_idx[j] for j in range(m) if j not in sampled_positions]

        sample_alice   = [st.alice_bits[i] for i in st.sampled_idx]
        sample_bob     = [st.bob_raw[i]   for i in st.sampled_idx]
        st.sample_qber = compute_qber(sample_alice, sample_bob)
        self.phase = "PARAM_EST"
        ok(f"[OK] Paraméterbecslés kész --> [7] lépés jön. Minta: {len(st.sampled_idx)}; QBER(sample): {st.sample_qber:.3f}")

    def decide_and_extract(self):
        if self.phase != "PARAM_EST":
            warn("[!] Előbb a PARAMETER ESTIMATION [6] lépést futtasd.")
            return

        st = self.st
        if st.sample_qber <= self.cfg.qber_threshold:
            st.kept_key = [st.alice_bits[i] for i in st.kept_idx]
            if len(st.kept_key) < self.cfg.min_key_len:
                st.kept_key = []  # dobjuk
                warn(f"[X] Elutasítva: kulcs túl rövid (len<{self.cfg.min_key_len}). Részletek megtekintése: [8]")
            else:
                ok(f"[OK] Elfogadva. Kulcshossz: {len(st.kept_key)}. Részletek megtekintése: [8]")

        else:
            st.kept_key = []
            warn("[X] Elutasítva: túl nagy minta-QBER. Részletek megtekintése: [8]")
        self.phase = "DECIDED"

    # --- megjelenítők ---

    def show_summary(self, colored_status: bool = True):
        st = self.st
        st.raw_qber = compute_qber(st.alice_bits, st.bob_raw)
        print("\n--- Összefoglaló ---")
        print(f"{CYAN}Fázis:{RESET} {self.phase}")
        print(f"Csatorna zajszintje: {self.cfg.channel_noise:.6f}  | zaj-flippek: {st.noise_flips}")
        print(f"Alice bitek : {bits_to_str(st.alice_bits) if st.alice_bits else ''}")
        print(f"Alice bázis : {bases_to_str(st.alice_bases) if st.alice_bases else ''}")
        print(f"Bob bázis   : {bases_to_str(st.bob_bases) if st.bob_bases else ''}")
        if st.bob_raw:
            print(f"Bob mérések : {bits_to_str(st.bob_raw)}")
        if self.cfg.eve_enabled and st.eve_bases:
            print(f"Eve bázisok : {bases_to_str(st.eve_bases)}")
            print(f"Eve eredm.  : {bits_to_str(st.eve_results)}")
        if st.sift_idx is not None:
            print(f"QBER(raw)   : {st.raw_qber:.3f}")
            print(f"Sift idx    : {st.sift_idx}")
            print(f"Sift(A)     : {''.join(str(b) for b in (st.sift_alice or []))}")
            print(f"Sift(B)     : {''.join(str(b) for b in (st.sift_bob   or []))}")
            print(f"QBER(full)  : {st.qber_full:.3f}" if st.qber_full is not None else "")
        if st.sampled_idx is not None:
            print(f"Minta idx   : {st.sampled_idx}")
            print(f"QBER(sample) : {st.sample_qber:.3f}" if st.sample_qber is not None else "")
        if st.kept_key is not None:
            ok = len(st.kept_key) > 0
            status = f"Kulcs       : {''.join(str(b) for b in st.kept_key)} (len={len(st.kept_key)})"
            if colored_status:
                color = GREEN if ok else RED
                verdict = f"{color}Kulcs állapota: {'ELFOGADVA' if ok else 'NINCS KULCS'}{RESET}"
                print(status)
                print(verdict)
            else:
                print(status)
        print("---------------------\n")

    # --- belső segédek ---

    def _prompt_bits_smart(self, n: int, msg: str) -> List[int]:
        while True:
            s = input(msg)
            filtered = re.findall(r"[01]", s)
            if len(filtered) >= n:
                return [int(c) for c in filtered[:n]]
            print(f"  {RED}Hiba:{RESET} legalább {n} darab 0/1 kell (de csak ennyit adtál: {len(filtered)}).")

    def _prompt_bases_smart(self, n: int, msg: str) -> List[int]:
        while True:
            s = input(msg).upper()
            filtered = [c for c in s if c in ("Z","X")]
            if len(filtered) >= n:
                return [0 if c == 'Z' else 1 for c in filtered[:n]]
            print(f"  {RED}Hiba:{RESET} legalább {n} darab Z/X kell (de csak ennyit adtál: {len(filtered)}).")

    def _select_eve_basis(self, i: int) -> int:
        mode = self.cfg.eve_basis_mode

        if mode == "Z":
            return 0
        if mode == "X":
            return 1
        if mode == "manual":
            if self.eve_manual_pattern is not None:
                return self.eve_manual_pattern[i]
            return self.rng.randint(0, 1)
        return self.rng.randint(0, 1)
    

# ====== Egygombos futtatás ======

def quick_run(cfg: Config):
    sess = BB84Session(cfg)
    sess.prepare()
    sess.eve_decide()
    sess.measure_transmit()
    sess.sift()
    sess.parameter_estimation()
    sess.decide_and_extract()
    sess.show_summary(colored_status=True)

# ====== Menü ======

def menu():
    cfg = Config()
    sess = BB84Session(cfg)
    settings_dirty = False  # [0] csak akkor engedélyezett, ha ez False

    while True:
        print(
f"""
================ BB84 Stepper =================
Két használati mód:
 - [0] Egygombos futtatás: csak akkor elérhető, ha még NEM módosítottad a beállításokat.
 - [1...7] Lépésenkénti (white-box) futás: minden fázist egymás után sorban indítasz manuálisan.

{CYAN}Jelenlegi fázis:{RESET} {sess.phase}
[0] BB84 futtatása jelenlegi beállításokkal és összefoglaló megtekintése
[1] Beállítások módosítása
[2] PREPARE (Alice/Bob előkészítés)
[3] EVE beállítás (intercept-resend)
[4] MEASURE (transzmisszió + Bob mér)
[5] SIFT (bázis-egyeztetés)
[6] PARAMETER ESTIMATION (minta + QBER)
[7] DECIDE & EXTRACT (döntés és kulcs)
[8] Összefoglaló megjelenítése
[9] Kilépés
"""
        )
        choice = input(f"{CYAN}Választás:{RESET} ").strip()

        if choice == "0":
            if settings_dirty:
                print(f"{RED}[!] Az egygombos futtatás csak érintetlen beállításokkal érhető el. "
                      f"Lépj végig a 2–7 lépéseken, vagy indítsd újra a programot.{RESET}")
            else:
                quick_run(cfg)
                # egygombos után is új session, hogy tiszta legyen a léptetés
                sess = BB84Session(cfg)

        elif choice == "1":
            configure(cfg, sess)
            settings_dirty = True  # bármi változtatás után tiltsuk a [0]-át

        elif choice == "2":
            sess.prepare()
        elif choice == "3":
            sess.eve_decide()
        elif choice == "4":
            sess.measure_transmit()
        elif choice == "5":
            sess.sift()
        elif choice == "6":
            sess.parameter_estimation()
        elif choice == "7":
            sess.decide_and_extract()
        elif choice == "8":
            sess.show_summary(colored_status=True)
        elif choice == "9":
            print("Bye bye!")
            break
        else:
            print("Ismeretlen opció.")

def configure(cfg: Config, sess: BB84Session):
    print("\n--- Beállítások ---")
    print(f"n_qubits          : {cfg.n_qubits}")
    print(f"seed              : {cfg.seed}")
    print(f"Alice bits mode   : {cfg.alice_bits_mode}  (random/manual)")
    print(f"Alice basis mode  : {cfg.alice_bases_mode} (random/manual)")
    print(f"Bob basis mode    : {cfg.bob_bases_mode}   (random/manual)")
    print(f"Eve enabled       : {cfg.eve_enabled}")
    print(f"Eve probability   : {cfg.eve_probability}")
    print(f"Eve basis mode    : {cfg.eve_basis_mode}  (random/manual/Z/X)")
    print(f"sample_fraction   : {cfg.sample_fraction}")
    print(f"qber_threshold    : {cfg.qber_threshold}")
    print(f"min_key_len       : {cfg.min_key_len}")
    print(f"channel_noise     : {cfg.channel_noise}")

    def ask_int(msg, cur):
        s = input(f"{msg} [{cur}]: ").strip()
        if s == "":
            return cur
        try:
            return int(s)
        except ValueError:
            print(f"{RED}Hiba:{RESET} egész számot vártam,de nem az jött, ezért meghagyom a default értéket: {cur}")
            return cur

    def ask_float(msg, cur):
        s = input(f"{msg} [{cur}]: ").strip()
        if s == "":
            return cur
        try:
            return float(s)
        except ValueError:
            print(f"{RED}Hiba:{RESET} valós számot vártam, de nem az jött, ezért meghagyom a default értéket: {cur}")
            return cur

    def ask_choice(msg, cur, allowed):
        s = input(f"{msg} [{cur}]: ").strip().lower()
        if s == "":
            return cur
        if s in allowed:
            return s
        print(f"Hiba: csak ezeket az értékeket lehetett volna megadni: {allowed}, ezért meghagyom a default értéket: {cur}")
        return cur

    cfg.n_qubits = max(1, ask_int("n_qubits", cfg.n_qubits))
    cfg.seed = ask_int("seed", cfg.seed)
    cfg.alice_bits_mode  = ask_choice("Alice bits mode (random/manual)",  cfg.alice_bits_mode,  {"random","manual"})
    cfg.alice_bases_mode = ask_choice("Alice basis mode (random/manual)", cfg.alice_bases_mode, {"random","manual"})
    cfg.bob_bases_mode   = ask_choice("Bob basis mode (random/manual)",   cfg.bob_bases_mode,   {"random","manual"})

    e = input(f"Eve enabled? (y/n) [{'y' if cfg.eve_enabled else 'n'}]: ").strip().lower()
    if e in ("y","yes","i","igen"):
        cfg.eve_enabled = True
    elif e in ("n","no","nem"):
        cfg.eve_enabled = False

    if cfg.eve_enabled:
        cfg.eve_probability = min(1.0, max(0.0, ask_float("Eve probability (0..1)", cfg.eve_probability)))
        eb = input(f"Eve basis mode (random/manual/Z/X) [{cfg.eve_basis_mode}]: ").strip().lower()
        if eb == "":
            pass
        elif eb in ("random","manual"):
            cfg.eve_basis_mode = eb
        elif eb in ("z","x"):
            cfg.eve_basis_mode = eb.upper()
        else:
            print(f"{RED}Hiba:{RESET} érvénytelen érték, ezért meghagyom a default értéket: {cfg.eve_basis_mode}")

    cfg.sample_fraction = min(1.0, max(0.0, ask_float("sample_fraction (0..1)", cfg.sample_fraction)))
    cfg.qber_threshold  = min(1.0, max(0.0, ask_float("qber_threshold (0..1)",  cfg.qber_threshold)))
    cfg.channel_noise = min(1.0, max(0.0, ask_float("channel_noise (0..1)", cfg.channel_noise)))
    cfg.min_key_len = max(0, ask_int("min_key_len", cfg.min_key_len))

    # új seed -> új RNG és teljes állapot reset
    sess.rng = random.Random(cfg.seed)
    sess.st = State()
    sess.phase = "INIT"
    ok("Beállítások frissítve --> [2] lépés jön.\n")

if __name__ == "__main__":
    try:
        menu()
    except KeyboardInterrupt:
        print("\nMegszakítva.")
        sys.exit(0)
