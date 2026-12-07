"""
config.py - Caricamento e validazione di config.toml

Aggiornato per supportare:
  - Sezione [setup] con profile_name (multi-setup, baseline guardian)
  - emergency.saturation_timeout_s (timer stelle sature)
  - SetupConfig esteso con pixel scale nativo/ridotto e toggle reducer_active
"""
from __future__ import annotations

import logging

try:
    import tomllib          # Python 3.11+
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]  # Python 3.10

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class SetupConfig:
    """Profilo setup ottico: pixel scale di guida (nativo/ridotto) e toggle riduttore."""
    profile_name: str = "default"
    guide_pixel_scale_arcsec_native:  float = 1.0
    guide_pixel_scale_arcsec_reduced: float = 1.0
    reducer_active: bool = False
    # Override runtime impostato da get_pixel_scale (NON parsato dal TOML).
    # None = scala sconosciuta da PHD2 -> usa i valori native/reduced del TOML.
    pixel_scale_override: Optional[float] = None

    @property
    def guide_pixel_scale_arcsec(self) -> float:
        """Pixel scale effettiva. Priorita': override runtime (da PHD2) > reduced/native (da TOML)."""
        if self.pixel_scale_override is not None:
            return self.pixel_scale_override
        return (self.guide_pixel_scale_arcsec_reduced
                if self.reducer_active
                else self.guide_pixel_scale_arcsec_native)


@dataclass
class PHD2Config:
    # §69 — 127.0.0.1 e NON "localhost". Il server eventi di PHD2 usa `wxIPV4address`
    # (event_server.cpp:2619): ascolta SOLO su IPv4. Su Windows `localhost` risolve prima
    # a ::1, dove PHD2 non puo' esserci per costruzione -> il tentativo IPv6 e' SEMPRE
    # sprecato e costa ~2 s per connessione (misurato sui log del 29/7: perfino un
    # ECONNREFUSED impiegava 2 s). Ricade anche sulla riconnessione per il restore
    # baseline durante lo shutdown. Un host REMOTO configurato a mano resta rispettato.
    host: str = "127.0.0.1"
    port: int = 4400


@dataclass
class DashboardConfig:
    host: str = "0.0.0.0"
    port: int = 8080


@dataclass
class ControlConfig:
    dry_run: bool = True
    interval_seconds: float = 10.0
    window_frames: int = 30
    cooldown_seconds: float = 30.0
    # §34 — accumulo baseline e popolamento dei campi di logging per OGNI guide-frame
    # (non solo sul tick interval_seconds). Corregge: (a) baseline lenta (contava i tick
    # da 10s -> ~30 min invece di ~6), (b) righe CSV fuori-tick con placeholder
    # (exposure_ms=0, diag_state=INSUFFICIENT) che gonfiavano l'"85% INSUFFICIENT".
    # Default true (shipped ON). A false: comportamento storico per-tick.
    per_frame_baseline: bool = True
    # §50 — INIT ai valori standard PHD2 all'inizio della guida (dopo calibrazione, prima
    # della baseline): stato iniziale NOTO -> log dei tester confrontabili. RA (Hysteresis)
    # aggr 70 / MinMove 0.20; DEC (Resist Switch) aggr 100 / MinMove 0.20. Algoritmo-aware:
    # applicato solo dove l'asse usa la scala frazionaria 'aggression' (skip+warning altrove).
    # I valori utente sono salvati dal Baseline Guardian e ripristinati allo shutdown pulito.
    # false = eredita i valori PHD2 correnti come oggi.
    init_to_phd2_standard: bool = True
    # §56 — kill-switch del fix re-init: true = comportamento legacy (orphan-check +
    # save_baseline + INIT §50 a OGNI initialize(), anche sulle ripartenze guida della
    # stessa sessione). Default false = init pesante SOLO al primo avvio del processo;
    # le ripartenze (autofocus/cambio filtro/ricentraggio) fanno un ri-aggancio leggero
    # che preserva le leve convergenti. La recovery vera post-crash resta invariata.
    full_reinit_on_restart: bool = False


@dataclass
class Thresholds:
    rms_high: float = 0.80
    rms_low: float = 0.35
    snr_low: float = 10.0
    spike_ratio_high: float = 0.30
    consecutive_frames: int = 5


@dataclass
class EmergencyConfig:
    auto_recovery: bool = True
    max_exposure_ms: int = 5000
    find_star_delay: int = 10
    saturation_timeout_s: int = 300


@dataclass
class AxisLimits:
    # Range armonizzati RA/DEC (§24): piu' dinamica nei due estremi.
    aggr_min: float = 35.0
    aggr_max: float = 90.0
    aggr_step_down: float = 5.0
    aggr_step_up: float = 2.0
    minmove_min: float = 0.15
    minmove_max: float = 0.85
    minmove_step: float = 0.05


@dataclass
class MinMoveCapConfig:
    """§51 — cap MinMove ADATTIVO. Il MinMove può salire per assorbire il seeing, ma mai
    oltre ciò che il setup può davvero raggiungere né oltre ciò che l'immagine tollera.
    Riferimento = baseline §44 FILTRATA nel tempo (EMA su ~decine di minuti): capacità
    reale media della notte, segue lentamente l'evoluzione senza inseguire le fluttuazioni.

      cap_arcsec = min( baseline_factor(k) × baseline_filtrata , imaging_ceiling_arcsec )
      cap_px     = cap_arcsec / pixel_scale

    k è un RAPPORTO (dead-band ÷ RMS raggiungibile) → scale-indipendente → UNIVERSALE (<1).
    imaging_ceiling è il requisito di imaging (stub di N5), setup-dependent: la dipendenza
    dalla scala di RIPRESA entra QUI, non in k.
    """
    enabled: bool = True
    baseline_factor: float = 0.8          # k universale (<1): dead-band = frazione dell'RMS raggiungibile
    imaging_ceiling_arcsec: float = 2.0   # tetto imaging per-setup (stub N5); default generoso
    filter_tau_minutes: float = 18.0      # costante di tempo dell'EMA sulla baseline §44


@dataclass
class BandaNominaleConfig:
    """§106 — recinto attorno al nominale (§104).

    Finche' il nominale era un numero fisso, l'unico modo di dire "quanto ti puoi
    allontanare" era GIUDICARE: serviva una diagnosi, una confidenza, un arbitro.
    Con un nominale MISURATO la domanda ha una risposta piu' semplice — la distanza
    da un numero noto — che non puo' essere incerta e si verifica con una sottrazione.

    Serve perche' il Guardian, per come e' costruito, quel ruolo non lo svolge:
    nella sessione 22-23/8 ha prodotto 294 CONFIRM, 0 ATTENUATE, 0 BLOCK, con la
    motivazione "diagnosi non confidente -> CONFIRM (fail-safe)". E' la scelta di
    sicurezza giusta, ma nel 78% dei tick la diagnosi e' UNCERTAIN: la via di
    sicurezza e' diventata l'unica via. Nel 24/8, con la stella persa per meta'
    notte, l'aggressivita' RA e' comunque scesa da 70 al pavimento 35 e il MinMove
    e' salito del 33% sopra il misurato: nessuno aveva il compito di fermarli.

    Il recinto NON impedisce mai di tornare verso il nominale, e non tocca il
    ripristino dei valori utente (che non passa da `_apply`).
    """
    enabled: bool = True
    # Distanza massima dal MinMove nominale, in pixel. Con nominale RA 0.6175 la
    # banda e' [0.42, 0.82]: il 24/8 l'escursione si e' fermata a 0.818.
    minmove_px: float = 0.20
    # Distanza massima dall'aggressivita' nominale, in punti di configurazione
    # (scala 0-100). Con nominale 70 la banda e' [50, 90].
    aggr_punti: float = 20.0


@dataclass
class GABaselineConfig:
    """§104 — baseline nominale dal Guiding Assistant di PHD2.

    Il GA misura ad anello aperto cio' che ad anello chiuso non e' osservabile.
    I suoi risultati diventano il NOMINALE dell'Agente: valore di partenza (§50),
    bersaglio del recupero simmetrico (§53) e definizione di "leve ammorbidite".

    Le soglie sotto sono criteri di ACCETTAZIONE della caratterizzazione, non
    parametri di controllo: servono a rifiutare una misura fatta male, non a
    modulare la guida.
    """
    enabled: bool = True
    # A SNR basso la dispersione misurata contiene il rumore di centroide, che il
    # GA non sa separare dal seeing: la raccomandazione MinMove esce gonfiata.
    snr_min: float = 30.0
    # Sotto 1.2 x MEASUREMENT_WINDOW_SIZE (120 s) GetMinMoveRecs non attiva lo
    # stimatore a finestre scorrevoli e usa la stima a finestra singola.
    elapsed_min_s: int = 144
    campioni_min: int = 60
    # §118 — SCARTARE una caratterizzazione perche' misurata ad altra posa non e'
    # una regola di PHD2: verificato sulla sorgente, la posa del GA viene salvata e
    # poi usata solo per MOSTRARLA nella griglia dei risultati. Premendo Applica,
    # PHD2 scrive il MinMove misurato qualunque sia la posa in uso. Spento per
    # difetto: la differenza di posa resta come avviso graduato, non come scarto.
    richiedi_posa_uguale: bool = False
    # Oltre questi giorni la caratterizzazione viene USATA lo stesso (il
    # MinMove segue il seeing TIPICO del sito, non quello della singola
    # notte) ma si avvisa che conviene rifarla. Senza questa regola una
    # misura di mesi prima verrebbe adottata in silenzio come se fosse
    # di stanotte.
    eta_avviso_giorni: int = 30
    # §117 — dottrina "Assistente a ogni sessione". Il seeing e' una proprieta'
    # della NOTTE, non del telescopio: la montatura e' la stessa da un anno, il
    # cielo cambia da sera a sera. Con questo attivo il criterio non e' piu'
    # "quanti giorni ha" ma "e' di questa sessione". Metti false per tornare alla
    # sola soglia in giorni.
    richiedi_ga_di_sessione: bool = True
    # §115 — errore di allineamento polare misurato dal GA. Non e' un criterio di
    # accettazione: una caratterizzazione fatta con la polare storta resta valida
    # (il MinMove misura il seeing, non la deriva). E' un avviso su un problema a
    # MONTE, che l'Agente non puo' correggere e non deve inseguire: la deriva in
    # DEC che ne nasce non e' seeing, e alzare MinMove per assorbirla peggiora la
    # guida invece di aggiustarla. La soglia e' quella che PHD2 stesso considera
    # significativa nel proprio strumento di allineamento.
    pa_error_avviso_arcmin: float = 5.0
    # Scarto oltre il quale si avvisa che il backlash raccomandato non e' stato
    # applicato. L'API PHD2 non espone il backlash: si puo' solo verificare.
    backlash_tolleranza: float = 0.20


@dataclass
class LoggingConfig:
    csv_dir: str = "logs"
    log_level: str = "INFO"
    # §69 — deduplica del retry di connessione a PHD2 (85% del log della notte 29/7).
    reconnect_verbose_attempts: int = 3       # tentativi loggati per esteso
    reconnect_heartbeat_minutes: float = 10.0 # battito durante la soppressione (0 = nessuno)


@dataclass
class PHD2LogConfig:
    log_dir: str = ""
    output_dir: str = "phd2_log"
    auto_import: bool = True


@dataclass
class ExposureDynamicConfig:
    enabled: bool = False
    # §95 — esposizione di RIFERIMENTO della sessione. None/0 = comportamento
    # storico (si adotta cio' che PHD2 ha all'avvio), mantenuto per chi non
    # vuole che l'Agente tocchi l'esposizione. Con un valore dichiarato, la
    # Base non puo' piu' essere ereditata da un boost della sessione prima.
    target_exposure_ms: Optional[int] = None
    # §111 — Path B (adattamento al seeing) non puo' uscire dall'intervallo
    # di posa che il Guiding Assistant ha misurato per questo setup. Fuori da
    # li' la posa e' sbagliata per MISURA, e nessuna condizione di guida lo
    # giustifica. Path A (perdita della stella) NON e' vincolato: perdere la
    # stella e' peggio di una posa subottimale.
    pathb_dentro_intervallo_ga: bool = True
    # §98 — la scala dei gradini, ESPLICITA. Salita e discesa percorrono questa
    # lista e nient'altro: e' l'unico modo per garantire che i due versi siano
    # simmetrici, perche' `x1.5` e `:1.5` non lo sono una volta passati dallo
    # snap ai tempi validi di PHD2. Lista vuota = comportamento storico
    # moltiplicativo (retrocompatibilita' per config vecchi).
    exposure_ladder_ms: list[int] = field(
        default_factory=lambda: [1000, 2000, 3000, 4000])
    # §95 — attesa fra due gradini di Path A (SNR). Piu' corta di cooldown_s
    # perche' con la SNR che crolla la stella si perde in fretta: aspettare 90 s
    # fra un gradino e l'altro puo' costare la stella.
    snr_step_cooldown_s: float = 45.0
    step_factor: float = 1.5
    max_steps_above_base: int = 2
    cooldown_s: float = 90.0
    spike_min: float = 0.25
    hfd_min_arcsec: float = 4.0
    peak_to_rms_ratio_min: float = 3.0
    nominal_for_seconds: float = 60.0
    # §35 — riselezione stella all'aumento esposizione (Path B). Se, dopo che Path B
    # ha alzato l'esposizione, la stella corrente SATURA al nuovo tempo, riseleziona
    # proattivamente una stella non satura (entro pochi secondi, non i 300s del timer).
    # Default true (shipped ON). pathb_restar_settle_frames = quanti "frame" (× durata
    # esposizione) attendere che il nuovo tempo sia attivo prima del check.
    # pathb_restar_cooldown_s = anti-flapping fra riselezioni successive.
    restar_on_pathb_saturation: bool = True
    pathb_restar_settle_frames: int = 2
    pathb_restar_cooldown_s: float = 120.0


@dataclass
class AutoCalibrationConfig:
    """Auto-configurazione: pixel scale da PHD2 + soglie RMS da baseline misurata."""
    enabled: bool = False
    use_phd2_pixel_scale: bool = True
    rms_high_factor: float = 1.3   # cuscinetto sopra baseline (§25: 1.5 -> 1.3 protegge focali lunghe)
    rms_low_factor: float = 0.75
    baseline_window_frames: int = 60
    # §40 — soglia SNR per il percorso baseline. 6.0 = pavimento "Minimum star SNR for
    # AutoFind" di default di PHD2 (ogni utente lo ha) -> la baseline si forma per tutti.
    # Resta <= snr_low (8) -> coerente. Decoupling: 6 = soglia RILEVAMENTO stella,
    # 8 = soglia CONTROLLO esposizione. Prima era 10 (bloccava le notti a SNR basso).
    baseline_min_snr: float = 6.0
    # Clamp proporzionale del cap su rms_high (§23, sostituisce il clamp fisso §22):
    # cap_efficace = clamp(rms_high_max_factor * pixel_scale, rms_high_min_arcsec, rms_high_max_arcsec)
    rms_high_max_factor: float = 2.0     # k del cap proporzionale: cap = k * pixel_scale
    rms_high_min_arcsec: float = 0.70    # pavimento assoluto del cap (era 0.50 in §22)
    rms_high_max_arcsec: float = 1.00    # tetto assoluto del cap (§24: era 3.00 in §23; benchmark "guida pulita")
    # Floor su rms_low derivato:
    rms_low_min_arcsec: float = 0.25     # pavimento assoluto su rms_low
    # Gate di rifiuto baseline: reject se baseline > max(baseline_reject_min_arcsec, baseline_reject_factor * scale)
    baseline_reject_factor: float = 3.0
    baseline_reject_min_arcsec: float = 1.50
    # §25 — Refresh ciclico baseline (regola tightest-wins): l'Agente non concede
    # mai reattività al cielo che peggiora, ma si adatta quando migliora.
    refresh_enabled: bool = True
    refresh_interval_seconds: float = 1800.0     # 30 minuti (solo modalità legacy tightest-wins)
    refresh_only_if_tighter: bool = True
    # §44 — baseline a rinnovo CONTINUO e BIDIREZIONALE. true (shipped): la baseline si
    # aggiorna in continuo su finestra mobile (best-fraction) e può SALIRE col peggiorare
    # del seeing (così un RMS alto-ma-stabile per la notte è NOMINAL, non SEEING spurio) o
    # stringersi col migliorare. Sostituisce l'attesa refresh_interval + tightest-wins §25.
    # false = comportamento legacy §25 (refresh ciclico ogni 1800s, solo se più stretta).
    # Il CAP §24 e il gate di rifiuto §23 restano attivi come tetto/backstop in entrambi i casi.
    baseline_track_bidirectional: bool = True

    # --- §33 — La baseline deve formarsi SEMPRE (prerequisito di P1) ---
    # Kill-switch dell'intero fix §33. A OFF: comportamento identico (baseline solo
    # da frame NOMINAL, mediana di tutti i campioni, gate rifiuto su valore assoluto,
    # nessun cap su rms_low). A ON (default): aggiunge il FALLBACK di formazione
    # (cosi' la baseline si forma anche nelle notti brutte, dove non esistono
    # baseline_window_frames frame NOMINAL), lo stimatore "miglior frazione", il cap
    # anti-inversione su rms_low e il rifiuto di fallback su instabilita'.
    # Valori PROVVISORI, da calibrare sui log multi-setup.
    baseline_always_form: bool = True
    # Fallback: se i baseline_window_frames campioni NOMINAL non si accumulano entro
    # questo numero di frame SNR-validi, la baseline si forma dalla finestra "tutti i
    # frame". Deve superare i frame tipici per riempire NOMINAL su una notte buona
    # (cosi' le notti buone restano sul percorso NOMINAL, nessuna regressione).
    baseline_fallback_frames: int = 180
    # Stimatore di fallback: mediana del MIGLIOR X% della finestra (la "miglior
    # prestazione raggiungibile nelle condizioni correnti", NON la mediana di tutto
    # che sovrastimerebbe).
    baseline_best_fraction: float = 0.33
    # Anti-inversione bande: rms_low <= ratio × rms_high (con baseline alta e rms_high
    # cappato a 1.00", impedisce rms_low > rms_high che romperebbe la logica).
    rms_low_high_ratio_max: float = 0.85
    # Rifiuto della baseline di FALLBACK (non su valore assoluto basso: una notte
    # brutta reale ha baseline alta ma legittima). Si rifiuta solo se la best fraction
    # e' instabile (CoV alto = transitorio/spazzatura) o oltre un tetto "guida
    # fondamentalmente rotta".
    baseline_fallback_max_cov: float = 0.50
    # --- §120 — ancoraggio della baseline al pavimento misurato dal GA ---
    # La baseline smette di essere solo "l'RMS che osservo" e diventa
    #   baseline = pavimento_di_stanotte (+) contributo_del_rig
    # dove il pavimento lo misura il Guiding Assistant ad anello aperto e il
    # contributo del rig se lo impara l'Agente. Rompe la circolarita': oggi
    # l'Agente misura se stesso e da li' decide cosa sia buono.
    # Senza pavimento (GA mai eseguito) tutto resta come prima.
    ancoraggio_ga_enabled: bool = True
    # Quante notti tenere per la mediana del contributo del rig. Le ULTIME N: il
    # rig migliora quando migliora la taratura, e una coda infinita terrebbe in
    # vita per sempre le notti mal tarate.
    rig_campioni_max: int = 5
    # Rete di sicurezza: se la baseline PREVISTA dal pavimento si discosta piu' di
    # questa frazione da quella OSSERVATA, vince l'osservata e lo si dice. Serve
    # contro un GA fatto in condizioni che non descrivono la sessione.
    ancoraggio_divergenza_max: float = 0.50
    baseline_fallback_reject_arcsec: float = 4.0
    # §40 — il FALLBACK §33 non deve essere congelato dalla soglia SNR alta: su una
    # notte genuinamente fioca (SNR < baseline_min_snr) la baseline si forma comunque
    # dai frame meno peggio (best-fraction), escludendo solo implosion e i frame sotto
    # il floor anti-garbage (= reject di rilevamento stella di PHD2). La soglia alta
    # baseline_min_snr PREFERISCE i frame migliori (percorso NOMINAL), non BLOCCA tutto.
    baseline_fallback_ignores_snr_gate: bool = True   # shipped ON (born-operative)
    baseline_fallback_min_snr: float = 3.0            # floor anti-garbage = reject PHD2


@dataclass
class LeverOptimizationConfig:
    """Satisfaction gate sul ramo guida-ottima (§30, Agente v2.3).

    Quando il gate è attivo e l'RMS dell'asse è gia' <= mediana baseline ×
    target_factor, il ramo di ottimizzazione del CASO 3 di _evaluate_axis
    NON spinge le leve verso la reattività (Aggr UP / MinMove DOWN). Le leve
    restano al loro valore corrente finche' il regime resta "guida ottima".
    Se l'RMS risale sopra la soglia, il gate rilascia automaticamente le leve
    e il CASO 3 torna a operare come da v2.2.

    Il gate NON modifica CASO 1 (degradato) ne' CASO 2 (oscillazione): l'asimmetria
    e' intenzionale. Quando il seeing peggiora, le leve continuano ad ammorbidirsi
    fino all'eventuale apertura dell'escalation gate (§19).
    """
    enabled: bool = True
    # Fattore moltiplicativo sulla mediana baseline. 1.0 = "ferma se RMS <= mediana".
    # 0.9 = piu' conservativo (ferma anche prima). 1.1 = piu' permissivo (lascia
    # esplorare un po' anche sopra mediana).
    target_factor: float = 1.0

    # --- §32 — Recupero MinMove nella banda morta (asimmetria leve §4) ---
    # Complemento speculare del satisfaction gate, sulla stessa ancora (mediana
    # baseline): §30 = "se rms <= mediana non spingere verso la reattivita'";
    # recupero = "se rms > mediana persistente nella banda morta, alza MinMove
    # verso la morbidezza". Corregge l'asimmetria storica (banda morta rms_low..
    # rms_high: MinMove scende su rms<rms_low ma risale solo su rms>rms_high, raro).
    # enabled=true di DEFAULT: e' la correzione di un comportamento base osservato
    # sul campo (v2.2/2.3/2.4), non una feature sperimentale. A OFF il comportamento
    # e' identico bit-per-bit alla v2.3. Floor minmove_min (0.15) NON toccato.
    minmove_recovery_enabled: bool = True
    # Corridoio di recupero: si alza MinMove finche' rms > mediana × questo fattore.
    minmove_recovery_factor: float = 1.0
    # Anti-windup: dopo K recuperi consecutivi senza calo dell'RMS ci si ferma
    # (RMS atmosferico, non correggibile dalle leve) -> niente windup verso minmove_max.
    recovery_no_progress_k: int = 3

    # --- §53: recupero SIMMETRICO guidato dall'esito (banda morta bidirezionale) ---
    # Chiude l'asimmetria allargamento/recupero: nella banda morta, se le leve sono più
    # MORBIDE dello standard §50 e la guida è STABILE, si prova a IRRIGIDIRE verso lo
    # standard (aggr SU / MinMove GIÙ), si misura l'esito, si TIENE se l'RMS regge/migliora,
    # si ammorbidisce (§32) solo se l'esito prova che serviva (allora è seeing vero).
    # Àncora del recupero = valori standard §50; il cap §51 resta il tetto in salita.
    # false = comportamento §32 attuale (solo-MinMove verso il morbido, ratchet).
    symmetric_recovery_enabled: bool = True
    recovery_stiffen_aggression: bool = True    # estende il recupero all'aggressività (oggi senza recupero)
    recovery_outcome_window_frames: int = 6     # frame su cui giudicare l'esito di un irrigidimento
    recovery_outcome_tolerance_factor: float = 1.05  # rms <= anchor×questo -> "regge" (continua); oltre -> STOP


@dataclass
class DiagnosticEngineConfig:
    """Seeing Diagnostic Engine (§31, Agente v2.4).

    Diagnosi causale del regime (SEEING / OVERCORRECTION / DRIFT / NOMINAL) da
    jitter + lag-1 + RMS + HFD + trend. `enabled=false` (default) => comportamento
    identico alla v2.3 (motore non istanziato). Quando enabled, `mode` sceglie tra
    `jitter` (motore unica autorita' su Aggr/MinMove, CASO 1/2/3 sospesi) e
    `guardian` (la v2.3 pilota; il motore conferma/attenua/blocca e micro-corregge).
    """
    enabled: bool = False          # DEFAULT spento = comportamento identico v2.3
    mode: str = "guardian"         # "jitter" | "guardian" (usato solo se enabled)
    # --- soglie diagnosi (relative alle reference EMA) ---
    min_frames: int = 30
    jitter_high_factor: float = 1.6
    hfd_high_factor: float = 1.25
    # §37: false (shipped) => HFD declassato a informativo, NON gatea SEEING/OVER/DRIFT
    # (sulla camera di guida e' cieco al seeing); true => gate §31 legacy (per A/B).
    hfd_gates_seeing: bool = False
    # §38: formazione reference robusta (best-fraction su finestra mobile, stile §33).
    # true (shipped) => jitter_ref/hfd_ref si formano sempre dai frame piu' calmi e
    # refs_ready dipende solo da jitter_ref; false => formazione EMA-in-NOMINAL §31 (A/B).
    refs_always_form: bool = True
    refs_window_frames: int = 120     # ampiezza finestra mobile dei campioni
    refs_best_fraction: float = 0.25  # quota di frame piu' calmi usata per la reference
    # campioni minimi prima di formare la reference: governa SOLO il ritardo iniziale
    # (la qualita' del best-fraction viene dalla finestra che cresce fino a refs_window).
    # 15 = robusto anche con reset frequenti (dither/exposure) restando "breve" (ordine §33).
    refs_warmup_frames: int = 15
    # §39: i riferimenti di calma (+ finestre §38) sopravvivono a dither/settle/mode
    # transition (non cambiano il regime del jitter) e si azzerano solo a cambio
    # esposizione/pixel-scale/target/restart. true (shipped) = preserva; false = azzera
    # sempre (comportamento §31, per A/B).
    preserve_refs_on_dither: bool = True
    lag1_oscillation_thresh: float = -0.35
    trend_drift_min: float = 0.05
    ema_alpha: float = 0.1
    # --- azione (entrambe le modalita') ---
    act_min_confidence: int = 60
    outcome_window_frames: int = 15
    warmup_frames_after_switch: int = 10
    # --- guardian ---
    guardian_min_confidence: int = 60      # sotto questa confidence il review CONFERMA sempre
    guardian_attenuate_factor: float = 0.5 # ampiezza ridotta quando il review ATTENUA una mossa v2.3
    guardian_action_factor: float = 0.4    # ampiezza delle micro-correzioni proprie di guardian (vs step pieni)
    # --- UI ---
    allow_dashboard_mode_switch: bool = False
    # §54 — sblocca la modalità JITTER DEPRECATA/sperimentale, mai validata sul campo;
    # scavalca il controllore outcome-first (CASO/§44/§50/§51/§53). Default false: la
    # richiesta di jitter (dashboard o config legacy) ricade su GUARDIAN con WARNING.
    allow_experimental_jitter: bool = False
    # --- §46 N8: fusione confidence con la trasparenza NINA (SOLO diagnosi SEEING) ---
    # NINA non comanda le leve: MODULA la fiducia del motore nel SEEING con una penalità
    # PROPORZIONALE al calo % di trasparenza (dead-band sul rumore -> ramp progressivo),
    # confermata su >= persist_subs pose (anti singolo frame anomalo). Effetto solo
    # "astieniti" (abbassa la confidence sotto il gate guardian); mai più aggressività.
    confidence_use_nina: bool = True       # born-operative; false = confidence PHD2-only (pre-N8)
    nina_deadband: float = 0.10            # calo % sotto cui la penalità è ~0 (rumore frame-to-frame)
    nina_full_deficit: float = 0.45        # calo % a cui la penalità è massima
    nina_max_penalty: int = 40             # punti di confidence sottratti al deficit pieno
    nina_persist_subs: int = 2             # pose consecutive di conferma prima di penalizzare
    # --- §47: esperimento OUTCOME-FIRST — ramo oscillazioni (reversibile) ---
    # false (default, proposta Alessandro): il motore NON emette azioni leva su
    # OVERCORRECTION/lag-1 (stato calcolato solo come informativo, proposal=None) e il
    # CASO2 v2.3 "oscillazione=trend" è disattivato. Tesi: una vera oscillazione
    # patologica si manifesta comunque come peggioramento di RMS/outcome (SEEING/§32/
    # Guardian restano gli attori). true = comportamento legacy (ramo oscillazioni attivo).
    # Codice dormiente dietro il flag: reversibile, nessuna cancellazione.
    oscillation_branch_enabled: bool = False


@dataclass
class AnalyzerConfig:
    """Analyzer (§36 — fix unità misura)."""
    # §36 — Le distanze di guida grezze da PHD2 (RADistanceRaw/DECDistanceRaw) sono in
    # PIXEL; le soglie/cap/reject sono in arcsec. Con questo flag l'ingest converte la
    # misura px→arcsec moltiplicando per la pixel-scale viva, così misura e soglie
    # combaciano su tutti i setup. Default true (SHIPPED ON): un fix di correttezza non
    # deve girare col bug. A false = comportamento buggato (misura in px), solo per A/B.
    convert_distance_to_arcsec: bool = True


@dataclass
class NinaTelemetryConfig:
    """§41 — canale in ingresso per la telemetria per-posa di NINA (Step 0).

    OPZIONALE e GRACEFUL: senza POST il comportamento dell'Agente è bit-identico
    a oggi. Nessun consumatore agisce sui dati in §41 (context-gating/trasparenza/
    safety/confidence = N1–N8, prompt successivi). enabled=True di default
    (born-operative, ma inerte finché il plugin non inoltra). enabled=False =
    kill-switch: l'endpoint risponde 200 {"accepted":false,"reason":"disabled"}.
    """
    enabled: bool = True
    staleness_seconds: float = 180.0   # PAVIMENTO della finestra di freschezza
    history_frames: int = 60           # storico in memoria per future baseline per-campo
    log_arrivals: bool = False         # se True, logga ogni arrivo (debug)
    # §43 — la freschezza è adattiva alla posa: effective_window =
    # max(staleness_seconds, staleness_exposure_factor × exposure_s ultima posa).
    # Le pose sono lunghe (300s) e la telemetria arriva una volta per posa: una
    # finestra fissa darebbe falsi "disconnesso". 0 disattiva l'adattività.
    staleness_exposure_factor: float = 1.5


@dataclass
class MeteoLocaleConfig:
    """§134 — stazione meteo locale (Ecowitt, «server di caricamento fai-da-te» col
    protocollo Ecowitt) -> POST /meteo/ecowitt. Solo ricezione ed esposizione in
    /status: nessuna decisione la legge. enabled=True di default, inerte finche' la
    stazione non invia. enabled=False = kill-switch (accepted=false, nulla salvato).
    """
    enabled: bool = True
    staleness_seconds: float = 180.0   # 3 invii persi (intervallo 60 s) -> lettura vecchia
    passkey: str = ""                  # vuoto = accetta ogni stazione; /status mostra quella vista
    salva_grezzi: bool = True          # prime notti: invii cosi' come arrivano, in logs/
    # §135 — livelli della condensa sul margine (aria meno punto di brina/rugiada, °C).
    # PROVVISORI: da tarare sulle notti vere. Solo informazione per la dashboard.
    soglia_verde_c: float = 5.0        # da qui in su: asciutto, la fascia non serve
    soglia_gialla_c: float = 3.0       # da qui a soglia_verde_c: attenzione; sotto: rischio


@dataclass
class NinaIndicesConfig:
    """§45 — Indici Layer-2 derivati dalla telemetria NINA (N1 Transparency Index).

    OPZIONALE/GRACEFUL: senza telemetria gli indici sono None e nulla cambia. Il
    riferimento è SEMPRE RELATIVO al campo+filtro corrente (rolling-high su finestra
    mobile, mai soglie assolute): un campo povero ma stabile resta CLEAR; un calo %
    rapido del conteggio stelle (velature/nubi) fa scendere l'indice → HAZE/CLOUD.
    """
    enabled: bool = True
    baseline_window_subs: int = 12     # finestra mobile (sotto-pose) per il riferimento per-filtro
    base_best_fraction: float = 0.5    # quota "alta" della finestra = cielo più limpido recente
    clear_above: float = 0.8           # TI >= -> CLEAR
    cloud_below: float = 0.5           # TI <  -> CLOUD (in mezzo: HAZE)
    hysteresis: float = 0.05           # margine anti-flicker sulle soglie di stato
    deadband_deficit: float = 0.10     # calo % sotto cui è rumore (non conta per confirmed_subs)
    # §66 — cricchetto del riferimento (anti "rana bollita"): il riferimento adotta
    # subito i miglioramenti, resta congelato mentre il cielo è già degradato e
    # rilascia i peggioramenti solo lentamente, a cielo sereno.
    ref_ratchet_enabled: bool = True       # false = kill-switch (comportamento §45)
    ref_release_half_life_min: float = 25.0  # emivita del rilascio verso il basso
    ref_freeze_max_min: float = 90.0        # tetto al congelamento (oltre = nuova normalita')
    ref_session_floor_frac: float = 0.70    # §67 pavimento: frazione minima del best di sessione

@dataclass
class GuideHealthConfig:
    """§68 — OSSERVABILITÀ del canale di guida (non qualità: quella è del motore).
    L'agente misura, il plugin decide. Finestre in SECONDI di tempo reale."""
    enabled: bool = True            # false = kill-switch (nessuna telemetria, /status inerte)
    error_window_s: float = 120.0   # finestra per il conteggio degli ErrorCode per-frame
    alert_window_s: float = 180.0   # entro quanto un Alert warning/error resta "corroborante"
    mass_window_s: float = 120.0    # finestra per la dispersione di StarMass
    # §71 — condizioni del "canale pronto" (gate della Recovery Probe, lato misura).
    # Consenso AND di condizioni binarie SOSTENUTE — mai uno score pesato (anti-§68).
    # L'asticella è DELIBERATAMENTE sopra il criterio di PHD2 ("stella agganciata"):
    # una sonda da 300 s merita un canale STABILE, non un riaggancio-lampo (3/8 23:40).
    ready_window_s: float = 90.0            # finestra della frazione di frame tracciati
    ready_min_tracked_fraction: float = 0.7 # quota minima di frame CON stella nella finestra
    ready_frame_max_age_s: float = 10.0     # frame che fluiscono ADESSO (≈2 esposizioni guida)
    ready_max_errors: int = 2               # ErrorCode recenti tollerati (finestra error_window_s)
    ready_min_samples: int = 10             # sotto questa base statistica: NON pronto
    # §126-bis — entro questa distanza (px) dalla posizione precedente la stella
    # selezionata da PHD2 e' la STESSA: il riferimento SNR resta. 15 px e' la regione
    # di ricerca di PHD2 di fabbrica ("Search region = 15 px" nell'intestazione dei
    # guide log del Minix). Un cambio filtro o un autofocus con la stessa stella non
    # deve piu' far reimparare il metro sotto le nubi (3/8 00:08).
    stessa_stella_px: float = 15.0


@dataclass
class RecoveryHintConfig:
    """§57/§126 — il sensore del cielo dalla SNR della stella guida (fluisce per-frame
    anche mentre NINA è in attesa UNSAFE e i light sono fermi).

    Pura MISURA (paletto 1): il tracker espone /status; a decidere SAFE/UNSAFE e' il
    plugin, con la guida come unico giudice del cielo (§126, §128). Dinamica (§57-bis,
    Gate): accumulatore leaky IN SECONDI DI TEMPO REALE —
    indipendente dal frame-rate di guida (0.5–4 s a seconda del setup) e fisicamente
    coerente con l'evoluzione del cielo. VALORI PROVVISORI da tarare sul campo."""
    enabled: bool = True
    snr_recover_frac: float = 0.8      # PROVVISORIO — buono se snr >= frac × snr_ref (pre-nube)
    snr_recover_floor: float = 25.0    # PROVVISORIO — floor assoluto (usato anche senza snr_ref)
    sustained_seconds: float = 60.0    # PROVVISORIO — secondi di segnale buono per active=true
    # §126-sexies — dopo un cambio di stella o di posa di guida avvenuto mentre il
    # monitor e' UNSAFE il sereno deve durare di piu': con la sola SNR una stella piu'
    # luminosa sotto la nube non si distingue da una piu' debole a cielo sereno.
    sustained_seconds_dopo_cambio_in_unsafe: float = 300.0
    # §76 — POLARITÀ OPPOSTA: evidenza che il cielo sta PEGGIORANDO, mentre N1 è
    # ancora fermo all'ultima posa buona. Tarati sulla notte 2026-08-04, dove la
    # SNR è crollata da ~70 a ~22 (31% del riferimento) fra le 23:07 e le 23:11,
    # mentre N1 ha riconosciuto le nubi solo alle 23:14 e il monitor è passato
    # UNSAFE alle 23:16: OTTO minuti di posa integralmente sotto le nubi.
    degrade_enabled: bool = True
    snr_degrade_frac: float = 0.5      # peggiora se snr <= frac × snr_ref (era 31% quella notte)
    degrade_sustained_seconds: float = 90.0   # sostegno richiesto: più lungo del recupero (60 s)
    degrade_min_ref: float = 15.0      # sotto questo snr_ref il rapporto non è affidabile
    # §126 — tetto al congelamento del riferimento SNR mentre la guida vede il cielo
    # degradato. Stesso principio e stesso valore di [n1] ref_freeze_max_min (§66):
    # oltre, il degrado stabile e' la nuova normalita' e il riferimento riprende a scendere.
    snr_ref_freeze_max_min: float = 90.0
    # §126-quater — "ponte" fra due stelle: se la guida vedeva gia' il cielo
    # DEGRADATO e l'ultimo dato della stella vecchia e' piu' recente di cosi' quando
    # arriva il primo della nuova, il riferimento si TRASPORTA col rapporto misurato
    # fra le due (stessa nube, stelle diverse). A cielo sereno si reimpara
    # (§126-quinquies: rigioco del 17/8, il rapporto fra due pose singole portava nel
    # metro nuovo un cambio di posa non visto, §126-sexies).
    # 120 s copre una ripartenza riuscita della sonda di guida (~80 s misurati sui
    # profili del Minix: timeout 50 s, assestamento) e un cambio filtro (~25 s).
    ponte_stella_max_s: float = 120.0
    drain_factor: float = 2.0          # PROVVISORIO — velocità di scarica (× dt) sui frame cattivi


@dataclass
class AgentConfig:
    setup: SetupConfig = field(default_factory=SetupConfig)
    phd2: PHD2Config = field(default_factory=PHD2Config)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    thresholds: Thresholds = field(default_factory=Thresholds)
    emergency: EmergencyConfig = field(default_factory=EmergencyConfig)
    ra: AxisLimits = field(default_factory=AxisLimits)
    dec: AxisLimits = field(default_factory=AxisLimits)   # §24: RA/DEC armonizzati
    minmove_cap: MinMoveCapConfig = field(default_factory=MinMoveCapConfig)   # §51
    ga_baseline: GABaselineConfig = field(default_factory=GABaselineConfig)   # §104
    banda: BandaNominaleConfig = field(default_factory=BandaNominaleConfig)   # §106
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    phd2_log: PHD2LogConfig = field(default_factory=PHD2LogConfig)
    exposure_dynamic: ExposureDynamicConfig = field(default_factory=ExposureDynamicConfig)
    auto_calibration: AutoCalibrationConfig = field(default_factory=AutoCalibrationConfig)
    lever_optimization: LeverOptimizationConfig = field(default_factory=LeverOptimizationConfig)
    diagnostic_engine: DiagnosticEngineConfig = field(default_factory=DiagnosticEngineConfig)
    analyzer: AnalyzerConfig = field(default_factory=AnalyzerConfig)
    nina_telemetry: NinaTelemetryConfig = field(default_factory=NinaTelemetryConfig)
    nina_indices: NinaIndicesConfig = field(default_factory=NinaIndicesConfig)
    recovery_hint: RecoveryHintConfig = field(default_factory=RecoveryHintConfig)      # §57 S2
    guide_health: GuideHealthConfig = field(default_factory=GuideHealthConfig)        # §68
    meteo_locale: MeteoLocaleConfig = field(default_factory=MeteoLocaleConfig)        # §134


def _normalize_loopback(host: str, what: str) -> str:
    """§69 — "localhost" -> "127.0.0.1" sui config esistenti.

    PHD2 ascolta solo su IPv4 (`wxIPV4address`), quindi il tentativo IPv6 che Windows
    fa per primo su "localhost" non puo' MAI riuscire: e' latenza pura (~2 s a
    connessione). Normalizziamo l'intento, non la scelta: qualunque altro host —
    incluso un PHD2 remoto — passa inalterato.
    """
    if isinstance(host, str) and host.strip().lower() == "localhost":
        logger.info("%s: 'localhost' -> '127.0.0.1' (§69: PHD2 ascolta solo su IPv4; "
                    "il tentativo IPv6 di 'localhost' costa ~2 s per connessione)", what)
        return "127.0.0.1"
    return host


def load_config(path: str | Path = "config.toml") -> AgentConfig:
    """Carica config.toml e ritorna un oggetto AgentConfig tipizzato."""
    p = Path(path)
    if not p.exists():
        return AgentConfig()

    with open(p, "rb") as f:
        raw = tomllib.load(f)

    cfg = AgentConfig()

    # Setup
    if "setup" in raw:
        s = raw["setup"]
        cfg.setup = SetupConfig(
            profile_name=str(s.get("profile_name", "")),
            guide_pixel_scale_arcsec_native=float(s.get("guide_pixel_scale_arcsec_native", 1.0)),
            guide_pixel_scale_arcsec_reduced=float(s.get("guide_pixel_scale_arcsec_reduced", 1.0)),
            reducer_active=bool(s.get("reducer_active", False)),
        )

    # PHD2
    if "phd2" in raw:
        phd2 = raw["phd2"]
        cfg.phd2.host = _normalize_loopback(phd2.get("host", cfg.phd2.host), "[phd2] host")
        cfg.phd2.port = phd2.get("port", cfg.phd2.port)

    # Dashboard
    if "dashboard" in raw:
        dash = raw["dashboard"]
        cfg.dashboard.host = dash.get("host", cfg.dashboard.host)
        cfg.dashboard.port = dash.get("port", cfg.dashboard.port)

    # Control
    if "control" in raw:
        ctrl = raw["control"]
        cfg.control.dry_run = ctrl.get("dry_run", cfg.control.dry_run)
        cfg.control.interval_seconds = ctrl.get(
            "interval_seconds", cfg.control.interval_seconds)
        cfg.control.window_frames = ctrl.get(
            "window_frames", cfg.control.window_frames)
        cfg.control.cooldown_seconds = ctrl.get(
            "cooldown_seconds", cfg.control.cooldown_seconds)
        cfg.control.per_frame_baseline = bool(ctrl.get(
            "per_frame_baseline", cfg.control.per_frame_baseline))
        cfg.control.init_to_phd2_standard = bool(ctrl.get(
            "init_to_phd2_standard", cfg.control.init_to_phd2_standard))
        # §56 — chiave assente (config pre-fix) => default False = nuovo comportamento.
        cfg.control.full_reinit_on_restart = bool(ctrl.get(
            "full_reinit_on_restart", cfg.control.full_reinit_on_restart))

    # Thresholds
    th_dict = raw.get("thresholds", {})
    cfg.thresholds = Thresholds(
        rms_high=float(th_dict.get("rms_high", 0.80)),
        rms_low=float(th_dict.get("rms_low", 0.35)),
        snr_low=float(th_dict.get("snr_low", 10.0)),
        spike_ratio_high=float(th_dict.get("spike_ratio_high", 0.30)),
        consecutive_frames=int(th_dict.get("consecutive_frames", 5)),
    )

    # Emergency
    em_dict = raw.get("emergency", {})
    cfg.emergency = EmergencyConfig(
        auto_recovery=bool(em_dict.get("auto_recovery", True)),
        max_exposure_ms=int(em_dict.get("max_exposure_ms", 5000)),
        find_star_delay=int(em_dict.get("find_star_delay", 10)),
        saturation_timeout_s=int(em_dict.get("saturation_timeout_s", 300)),
    )

    # Axis limits
    if "limits" in raw:
        for axis_key, target in [("ra", cfg.ra), ("dec", cfg.dec)]:
            if axis_key in raw["limits"]:
                ax = raw["limits"][axis_key]
                target.aggr_min = ax.get("aggr_min", target.aggr_min)
                target.aggr_max = ax.get("aggr_max", target.aggr_max)
                target.aggr_step_down = ax.get(
                    "aggr_step_down", target.aggr_step_down)
                target.aggr_step_up = ax.get("aggr_step_up", target.aggr_step_up)
                target.minmove_min = ax.get("minmove_min", target.minmove_min)
                target.minmove_max = ax.get("minmove_max", target.minmove_max)
                target.minmove_step = ax.get("minmove_step", target.minmove_step)
        # §51 — cap MinMove adattivo: chiavi scalari sotto [limits] (accanto a [limits.ra/dec]).
        lim = raw["limits"]
        cfg.minmove_cap = MinMoveCapConfig(
            enabled=bool(lim.get("minmove_cap_adaptive_enabled", True)),
            baseline_factor=float(lim.get("minmove_cap_baseline_factor", 0.8)),
            imaging_ceiling_arcsec=float(lim.get("minmove_imaging_ceiling_arcsec", 2.0)),
            filter_tau_minutes=float(lim.get("baseline_filter_tau_minutes", 18.0)),
        )
        # §106 — recinto attorno al nominale, accanto agli altri limiti.
        cfg.banda = BandaNominaleConfig(
            enabled=bool(lim.get("banda_enabled", True)),
            minmove_px=float(lim.get("banda_minmove_px", 0.20)),
            aggr_punti=float(lim.get("banda_aggr_punti", 20.0)),
        )

    # §104 — baseline dal Guiding Assistant
    if "ga_baseline" in raw:
        gb = raw["ga_baseline"]
        cfg.ga_baseline = GABaselineConfig(
            enabled=bool(gb.get("enabled", True)),
            snr_min=float(gb.get("snr_min", 30.0)),
            elapsed_min_s=int(gb.get("elapsed_min_s", 144)),
            campioni_min=int(gb.get("campioni_min", 60)),
            richiedi_posa_uguale=bool(gb.get("richiedi_posa_uguale", False)),
            eta_avviso_giorni=int(gb.get("eta_avviso_giorni", 30)),
            pa_error_avviso_arcmin=float(gb.get("pa_error_avviso_arcmin", 5.0)),
            richiedi_ga_di_sessione=bool(gb.get("richiedi_ga_di_sessione", True)),
            backlash_tolleranza=float(gb.get("backlash_tolleranza", 0.20)),
        )

    # Logging
    if "logging" in raw:
        lg = raw["logging"]
        cfg.logging.csv_dir = lg.get("csv_dir", cfg.logging.csv_dir)
        cfg.logging.log_level = lg.get("log_level", cfg.logging.log_level)
        cfg.logging.reconnect_verbose_attempts = int(
            lg.get("reconnect_verbose_attempts", cfg.logging.reconnect_verbose_attempts))
        cfg.logging.reconnect_heartbeat_minutes = float(
            lg.get("reconnect_heartbeat_minutes", cfg.logging.reconnect_heartbeat_minutes))

    # PHD2 log import
    if "phd2_log" in raw:
        pl = raw["phd2_log"]
        cfg.phd2_log.log_dir = pl.get("log_dir", cfg.phd2_log.log_dir)
        cfg.phd2_log.output_dir = pl.get("output_dir", cfg.phd2_log.output_dir)
        cfg.phd2_log.auto_import = bool(pl.get("auto_import", cfg.phd2_log.auto_import))

    # Exposure dynamic (sezione opzionale — default se mancante per retrocompatibilità)
    if "exposure_dynamic" in raw:
        ed = raw["exposure_dynamic"]
        if "guide_pixel_scale_arcsec" in ed:
            logger.debug(
                "Campo legacy `guide_pixel_scale_arcsec` in [exposure_dynamic] ignorato "
                "— usare [setup]"
            )
        cfg.exposure_dynamic = ExposureDynamicConfig(
            enabled=bool(ed.get("enabled", False)),
            target_exposure_ms=(int(ed["target_exposure_ms"])
                                if ed.get("target_exposure_ms") else None),
            pathb_dentro_intervallo_ga=bool(
                ed.get("pathb_dentro_intervallo_ga", True)),
            exposure_ladder_ms=[int(x) for x in ed.get(
                "exposure_ladder_ms", [1000, 2000, 3000, 4000])],
            snr_step_cooldown_s=float(ed.get("snr_step_cooldown_s", 45.0)),
            step_factor=float(ed.get("step_factor", 1.5)),
            max_steps_above_base=int(ed.get("max_steps_above_base", 2)),
            cooldown_s=float(ed.get("cooldown_s", 90.0)),
            spike_min=float(ed.get("spike_min", 0.25)),
            hfd_min_arcsec=float(ed.get("hfd_min_arcsec", 4.0)),
            peak_to_rms_ratio_min=float(ed.get("peak_to_rms_ratio_min", 3.0)),
            nominal_for_seconds=float(ed.get("nominal_for_seconds", 60.0)),
            restar_on_pathb_saturation=bool(ed.get("restar_on_pathb_saturation", True)),
            pathb_restar_settle_frames=int(ed.get("pathb_restar_settle_frames", 2)),
            pathb_restar_cooldown_s=float(ed.get("pathb_restar_cooldown_s", 120.0)),
        )

        # §98 (regola 2) — la Base puo' stare solo sui DUE GRADINI PIU' BASSI
        # della scala. Non e' un capriccio: 4 s deve essere una condizione
        # RAGGIUNTA in base ai dati della guida, mai un punto di partenza. Un
        # valore intermedio verrebbe altrimenti trasformato in silenzio in una
        # base diversa da quella scritta, ed e' esattamente il tipo di sorpresa
        # che il §95 e' nato per eliminare.
        # §112 — QUI resta solo un controllo di sanita'. La regola vera — "la base
        # deve lasciare margine per salire" — dipende dalla scala DERIVATA
        # dall'intervallo misurato dal Guiding Assistant, che al caricamento del
        # config non e' ancora noto: si valuta a runtime in `_reconcile_base_exposure`.
        #
        # La vecchia regola era `exposure_ladder_ms[:2]`, cioe' "i due gradini piu'
        # bassi": esprimeva l'intenzione giusta come POSIZIONE in una lista scritta a
        # mano. Conseguenza: un setup a cui il GA raccomanda 3 s non poteva
        # dichiararlo, per un motivo senza rapporto con la fisica.
        _ed = cfg.exposure_dynamic
        if _ed.target_exposure_ms is not None and _ed.target_exposure_ms <= 0:
            logger.error("[config] target_exposure_ms=%s non valido: ignorato.",
                         _ed.target_exposure_ms)
            _ed.target_exposure_ms = None

    # Auto-calibration (sezione opzionale — default se mancante per retrocompatibilita')
    if "auto_calibration" in raw:
        a = raw["auto_calibration"]
        cfg.auto_calibration = AutoCalibrationConfig(
            enabled=bool(a.get("enabled", False)),
            use_phd2_pixel_scale=bool(a.get("use_phd2_pixel_scale", True)),
            rms_high_factor=float(a.get("rms_high_factor", 1.3)),
            rms_low_factor=float(a.get("rms_low_factor", 0.75)),
            baseline_window_frames=int(a.get("baseline_window_frames", 60)),
            baseline_min_snr=float(a.get("baseline_min_snr", 6.0)),
            rms_high_max_factor=float(a.get("rms_high_max_factor", 2.0)),
            rms_high_min_arcsec=float(a.get("rms_high_min_arcsec", 0.70)),
            rms_high_max_arcsec=float(a.get("rms_high_max_arcsec", 1.00)),
            rms_low_min_arcsec=float(a.get("rms_low_min_arcsec", 0.25)),
            baseline_reject_factor=float(a.get("baseline_reject_factor", 3.0)),
            baseline_reject_min_arcsec=float(a.get("baseline_reject_min_arcsec", 1.50)),
            refresh_enabled=bool(a.get("refresh_enabled", True)),
            refresh_interval_seconds=float(a.get("refresh_interval_seconds", 1800.0)),
            refresh_only_if_tighter=bool(a.get("refresh_only_if_tighter", True)),
            baseline_track_bidirectional=bool(a.get("baseline_track_bidirectional", True)),
            baseline_always_form=bool(a.get("baseline_always_form", True)),
            baseline_fallback_frames=int(a.get("baseline_fallback_frames", 180)),
            baseline_best_fraction=float(a.get("baseline_best_fraction", 0.33)),
            rms_low_high_ratio_max=float(a.get("rms_low_high_ratio_max", 0.85)),
            baseline_fallback_max_cov=float(a.get("baseline_fallback_max_cov", 0.50)),
            ancoraggio_ga_enabled=bool(a.get("ancoraggio_ga_enabled", True)),
            rig_campioni_max=int(a.get("rig_campioni_max", 5)),
            ancoraggio_divergenza_max=float(a.get("ancoraggio_divergenza_max", 0.50)),
            baseline_fallback_reject_arcsec=float(a.get("baseline_fallback_reject_arcsec", 4.0)),
            baseline_fallback_ignores_snr_gate=bool(a.get("baseline_fallback_ignores_snr_gate", True)),
            baseline_fallback_min_snr=float(a.get("baseline_fallback_min_snr", 3.0)),
        )

    # §30 — Satisfaction gate (sezione opzionale; assente -> default dataclass)
    if "lever_optimization" in raw:
        lo = raw["lever_optimization"]
        cfg.lever_optimization = LeverOptimizationConfig(
            enabled=bool(lo.get("enabled", True)),
            target_factor=float(lo.get("target_factor", 1.0)),
            minmove_recovery_enabled=bool(lo.get("minmove_recovery_enabled", True)),
            minmove_recovery_factor=float(lo.get("minmove_recovery_factor", 1.0)),
            recovery_no_progress_k=int(lo.get("recovery_no_progress_k", 3)),
            symmetric_recovery_enabled=bool(lo.get("symmetric_recovery_enabled", True)),
            recovery_stiffen_aggression=bool(lo.get("recovery_stiffen_aggression", True)),
            recovery_outcome_window_frames=int(lo.get("recovery_outcome_window_frames", 6)),
            recovery_outcome_tolerance_factor=float(lo.get("recovery_outcome_tolerance_factor", 1.05)),
        )

    # §31 — Seeing Diagnostic Engine (sezione opzionale; assente -> default).
    # Validazione mode: valore ignoto -> fallback "guardian" con WARNING.
    if "diagnostic_engine" in raw:
        de = raw["diagnostic_engine"]
        mode = str(de.get("mode", "guardian"))
        if mode not in ("jitter", "guardian"):
            logger.warning("[diagnostic_engine] mode '%s' ignoto -> guardian", mode)
            mode = "guardian"
        # §54 — JITTER deprecata/sperimentale (mai validata; scavalca CASO/§44/§50/§51/§53).
        # Un config legacy con mode="jitter" ricade su GUARDIAN se allow_experimental_jitter è
        # false (default). Solo il flag esplicito la abilita (percorso di validazione deliberata).
        allow_jitter = bool(de.get("allow_experimental_jitter", False))
        if mode == "jitter" and not allow_jitter:
            logger.warning(
                "[diagnostic_engine] mode='jitter' DEPRECATO e non validato "
                "(scavalca §44/§50/§51/§53) -> GUARDIAN. Impostare "
                "allow_experimental_jitter=true per esercitarlo deliberatamente.")
            mode = "guardian"
        cfg.diagnostic_engine = DiagnosticEngineConfig(
            enabled=bool(de.get("enabled", False)),
            mode=mode,
            min_frames=int(de.get("min_frames", 30)),
            jitter_high_factor=float(de.get("jitter_high_factor", 1.6)),
            hfd_high_factor=float(de.get("hfd_high_factor", 1.25)),
            hfd_gates_seeing=bool(de.get("hfd_gates_seeing", False)),
            refs_always_form=bool(de.get("refs_always_form", True)),
            refs_window_frames=int(de.get("refs_window_frames", 120)),
            refs_best_fraction=float(de.get("refs_best_fraction", 0.25)),
            refs_warmup_frames=int(de.get("refs_warmup_frames", 15)),
            preserve_refs_on_dither=bool(de.get("preserve_refs_on_dither", True)),
            lag1_oscillation_thresh=float(de.get("lag1_oscillation_thresh", -0.35)),
            trend_drift_min=float(de.get("trend_drift_min", 0.05)),
            ema_alpha=float(de.get("ema_alpha", 0.1)),
            act_min_confidence=int(de.get("act_min_confidence", 60)),
            outcome_window_frames=int(de.get("outcome_window_frames", 15)),
            warmup_frames_after_switch=int(de.get("warmup_frames_after_switch", 10)),
            guardian_min_confidence=int(de.get("guardian_min_confidence", 60)),
            guardian_attenuate_factor=float(de.get("guardian_attenuate_factor", 0.5)),
            guardian_action_factor=float(de.get("guardian_action_factor", 0.4)),
            allow_dashboard_mode_switch=bool(de.get("allow_dashboard_mode_switch", False)),
            confidence_use_nina=bool(de.get("confidence_use_nina", True)),
            nina_deadband=float(de.get("nina_deadband", 0.10)),
            nina_full_deficit=float(de.get("nina_full_deficit", 0.45)),
            nina_max_penalty=int(de.get("nina_max_penalty", 40)),
            nina_persist_subs=int(de.get("nina_persist_subs", 2)),
            oscillation_branch_enabled=bool(de.get("oscillation_branch_enabled", False)),
            allow_experimental_jitter=allow_jitter,
        )

    # §36 — Analyzer (sezione opzionale; assente -> default = conversione ATTIVA)
    if "analyzer" in raw:
        an = raw["analyzer"]
        cfg.analyzer = AnalyzerConfig(
            convert_distance_to_arcsec=bool(an.get("convert_distance_to_arcsec", True)),
        )

    # §41 — Telemetria NINA (sezione opzionale; assente -> default born-operative
    # enabled=True ma inerte finché nessuno POSTa). Vedi NinaTelemetryConfig.
    if "nina_telemetry" in raw:
        nt = raw["nina_telemetry"]
        cfg.nina_telemetry = NinaTelemetryConfig(
            enabled=bool(nt.get("enabled", True)),
            staleness_seconds=float(nt.get("staleness_seconds", 180.0)),
            history_frames=int(nt.get("history_frames", 60)),
            log_arrivals=bool(nt.get("log_arrivals", False)),
            staleness_exposure_factor=float(nt.get("staleness_exposure_factor", 1.5)),
        )

    # §45 — Indici NINA (N1 Transparency). Sezione opzionale; assente -> default attivo.
    if "nina_indices" in raw:
        ni = raw["nina_indices"]
        cfg.nina_indices = NinaIndicesConfig(
            enabled=bool(ni.get("enabled", True)),
            baseline_window_subs=int(ni.get("baseline_window_subs", 12)),
            base_best_fraction=float(ni.get("base_best_fraction", 0.5)),
            clear_above=float(ni.get("clear_above", 0.8)),
            cloud_below=float(ni.get("cloud_below", 0.5)),
            hysteresis=float(ni.get("hysteresis", 0.05)),
            deadband_deficit=float(ni.get("deadband_deficit", 0.10)),
            ref_ratchet_enabled=bool(ni.get("ref_ratchet_enabled", True)),
            ref_release_half_life_min=float(ni.get("ref_release_half_life_min", 25.0)),
            ref_freeze_max_min=float(ni.get("ref_freeze_max_min", 90.0)),
            ref_session_floor_frac=float(ni.get("ref_session_floor_frac", 0.70)),
        )

    # §68 — osservabilità del canale di guida. Retrocompat: sezione assente -> default.
    if "guide_health" in raw:
        gh = raw["guide_health"]
        cfg.guide_health = GuideHealthConfig(
            enabled=bool(gh.get("enabled", True)),
            error_window_s=float(gh.get("error_window_s", 120.0)),
            alert_window_s=float(gh.get("alert_window_s", 180.0)),
            mass_window_s=float(gh.get("mass_window_s", 120.0)),
        )
        gh = raw["guide_health"]
        cfg.guide_health.ready_window_s = float(gh.get("ready_window_s", cfg.guide_health.ready_window_s))
        cfg.guide_health.ready_min_tracked_fraction = float(
            gh.get("ready_min_tracked_fraction", cfg.guide_health.ready_min_tracked_fraction))
        cfg.guide_health.ready_frame_max_age_s = float(
            gh.get("ready_frame_max_age_s", cfg.guide_health.ready_frame_max_age_s))
        cfg.guide_health.ready_max_errors = int(gh.get("ready_max_errors", cfg.guide_health.ready_max_errors))
        cfg.guide_health.ready_min_samples = int(gh.get("ready_min_samples", cfg.guide_health.ready_min_samples))
        cfg.guide_health.stessa_stella_px = float(
            gh.get("stessa_stella_px", cfg.guide_health.stessa_stella_px))

    # §57 — recovery auto-starting: S1 (sonda fail-safe, parametri di riferimento del
    # template) + S2 (hint SNR-guida). Retrocompat: sezioni assenti -> default.
    if "recovery_hint" in raw:
        rh = raw["recovery_hint"]
        cfg.recovery_hint = RecoveryHintConfig(
            enabled=bool(rh.get("enabled", True)),
            snr_recover_frac=float(rh.get("snr_recover_frac", 0.8)),
            snr_recover_floor=float(rh.get("snr_recover_floor", 25.0)),
            sustained_seconds=float(rh.get("sustained_seconds", 60.0)),
            drain_factor=float(rh.get("drain_factor", 2.0)),
        )
        rh = raw["recovery_hint"]
        cfg.recovery_hint.degrade_enabled = bool(
            rh.get("degrade_enabled", cfg.recovery_hint.degrade_enabled))
        cfg.recovery_hint.snr_degrade_frac = float(
            rh.get("snr_degrade_frac", cfg.recovery_hint.snr_degrade_frac))
        cfg.recovery_hint.degrade_sustained_seconds = float(
            rh.get("degrade_sustained_seconds", cfg.recovery_hint.degrade_sustained_seconds))
        cfg.recovery_hint.degrade_min_ref = float(
            rh.get("degrade_min_ref", cfg.recovery_hint.degrade_min_ref))
        cfg.recovery_hint.snr_ref_freeze_max_min = float(
            rh.get("snr_ref_freeze_max_min", cfg.recovery_hint.snr_ref_freeze_max_min))
        cfg.recovery_hint.ponte_stella_max_s = float(
            rh.get("ponte_stella_max_s", cfg.recovery_hint.ponte_stella_max_s))
        cfg.recovery_hint.sustained_seconds_dopo_cambio_in_unsafe = float(
            rh.get("sustained_seconds_dopo_cambio_in_unsafe",
                   cfg.recovery_hint.sustained_seconds_dopo_cambio_in_unsafe))

    # §134 — stazione meteo locale. Sezione assente -> default (attivo ma inerte).
    if "meteo_locale" in raw:
        ml = raw["meteo_locale"]
        cfg.meteo_locale = MeteoLocaleConfig(
            enabled=bool(ml.get("enabled", True)),
            staleness_seconds=float(ml.get("staleness_seconds", 180.0)),
            passkey=str(ml.get("passkey", "") or ""),
            salva_grezzi=bool(ml.get("salva_grezzi", True)),
            soglia_verde_c=float(ml.get("soglia_verde_c", 5.0)),
            soglia_gialla_c=float(ml.get("soglia_gialla_c", 3.0)),
        )
        # §135 — soglie incoerenti (giallo non sotto il verde, o negative): si torna ai
        # valori di fabbrica invece di mostrare livelli senza senso o fermare l'Agente.
        m = cfg.meteo_locale
        if not (0.0 <= m.soglia_gialla_c < m.soglia_verde_c):
            logger.warning("[meteo_locale] soglie della condensa incoerenti (verde %.1f, "
                           "gialla %.1f): uso 5.0 e 3.0", m.soglia_verde_c, m.soglia_gialla_c)
            m.soglia_verde_c, m.soglia_gialla_c = 5.0, 3.0

    return cfg
