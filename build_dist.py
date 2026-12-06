"""
build_dist.py — Crea un pacchetto di distribuzione ZIP stand-alone
per l'agente e lo strumento diagnostico.
"""
import os
import shutil
import subprocess
from pathlib import Path

from phd2_agent.__about__ import (
    __project_name__, __short_name__, __version__,
    __author__, __copyright__, __contact_telegram__,
)
from version_info_template import write_version_info


def run_cmd(cmd):
    print(f"Eseguo: {' '.join(cmd)}")
    subprocess.run(cmd, check=True)

def main():
    base_dir = Path(os.getcwd())
    dist_dir = base_dir / "dist" / "PHD2_AdaptiveAgent"

    # 1. Pulisci la build folder
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    # 2. Genera version_info.txt da phd2_agent/__about__.py (§26: metadata
    # Windows dell'.exe — versione letta da __about__.py by Alessandro Curci).
    print("\n>>> Genero version_info.txt da __about__.py...")
    write_version_info("version_info.txt")

    # 3. Build dell'agente principale (usa il .spec che include scipy hidden imports)
    print("\n>>> Costruisco PHD2_Agent.exe (da PHD2_Agent.spec)...")
    run_cmd(["pyinstaller", "--noconfirm", "PHD2_Agent.spec"])
    
    # Rinomina la directory output di pyinstaller a "PHD2_AdaptiveAgent"
    pyinst_out = base_dir / "dist" / "PHD2_Agent"
    
    # 3. Build del diagnostico (eseguibile singolo indipendente dentro la cartella del main)
    print("\n>>> Costruisco diagnostic.exe...")
    run_cmd([
        "pyinstaller",
        "--noconfirm",
        "--onefile",
        "--name", "Diagnostica_Connessione",
        "diagnostic.py"
    ])
    
    # 4. Sposta i file nella cartella finale
    print("\n>>> Assemblo il pacchetto...")
    final_output = base_dir / "Pacchetto_Distribuzione"
    if final_output.exists():
        shutil.rmtree(final_output)
    
    # Rinomina την cartella PHD2_Agent creata al passo 2
    shutil.copytree(pyinst_out, final_output)
    
    # Sposta l'exe diagnostico dentro quella cartella
    diag_exe = base_dir / "dist" / "Diagnostica_Connessione.exe"
    if diag_exe.exists():
        shutil.copy(diag_exe, final_output / "Diagnostica_Connessione.exe")
    
    # Copia config unico
    shutil.copy("config.toml", final_output / "config.toml")

    # Copia file .bat (config unico). §58: agente in background -> Avvia (start
    # detached), Arresta (POST /shutdown graceful), Mostra_Log (viewer sicuro).
    bat_files = [
        "Avvia.bat",
        "Arresta.bat",
        "Mostra_Log.bat",
        "Sblocca_Firewall_8080.bat",
    ]
    for bat_file in bat_files:
        if Path(bat_file).exists():
            shutil.copy(bat_file, final_output / bat_file)
    
    # Copia la dashboard
    shutil.copytree("dashboard", final_output / "dashboard")
    
    # Crea una cartella per i logs offline
    (final_output / "phd2_log").mkdir(exist_ok=True)
    
    # File readme "Come avviare" - copertina branded §26 + nota plugin NINA §27
    leggimi_text = f"""\
============================================================
 {__project_name__} v{__version__}
 by {__author__}
 Copyright (c) 2026 Alessandro Curci
 Community Telegram: {__contact_telegram__}
============================================================

L'agente e' auto-configurante: legge la pixel scale di guida
direttamente da PHD2 e deriva da solo le soglie RMS dalla
baseline misurata sul campo. Un solo config.toml, un solo Avvia.bat.

PASSI:
1. Apri PHD2 e SELEZIONA IL PROFILO del telescopio che stai usando
   (es. 'RC8', 'Askar 71F ridotto'). La focale del profilo determina
   la pixel scale che l'agente legge automaticamente.
2. In PHD2 vai in Strumenti -> Abilita Server, poi avvia la guida.
3. (Opzionale) Esegui 'Diagnostica_Connessione.exe' per il test connessione.
4. Esegui 'Avvia.bat' per avviare l'agente. NOVITA': l'agente lavora in
   BACKGROUND, senza finestra DOS. Per vedere cosa sta facendo:
   'Mostra_Log.bat' (finestra di sola lettura: CHIUDERLA E' SEMPRE SICURO)
   oppure la dashboard. Per fermarlo in modo pulito: 'Arresta.bat'
   (ripristina i parametri PHD2). Col plugin NINA v1.7+ avvio e arresto
   sono AUTOMATICI (opzione 'Auto-launch' nelle impostazioni del plugin).
5. Apri la dashboard live (DUE MODI - scegli quello che preferisci):
   a) Browser web: http://localhost:8080 (sempre disponibile, anche da
      tablet/secondo monitor/PC remoto sulla stessa rete).
   b) Plugin NINA opzionale: se hai installato (*) il plugin "Adaptive
      Agent for PHD2 - Dashboard" dentro NINA, la dashboard appare gia'
      dentro il pannello dockable di NINA - non serve aprire il browser.
   Nella card 'Auto-calibrazione' vedrai la pixel scale rilevata e
   il progresso della baseline (es. 12/60 -> 60/60).
   In alto a destra nella dashboard il pulsante "Guida" spiega
   installazione e uso, in italiano e in inglese.

SEQUENZA TIPICA SE USI ANCHE IL PLUGIN NINA:
   PHD2 -> Avvia.bat -> NINA. Il pannello NINA carica la dashboard
   automaticamente. Se NINA era gia' aperto prima dell'agente, basta
   premere 'Riprova' nel pannello dopo aver lanciato Avvia.bat.

Per cambiare telescopio basta selezionare un altro profilo in PHD2:
pixel scale e soglie si adattano da sole, senza toccare alcun file.

NOVITA' v2.3 (Satisfaction gate sulla mediana baseline):
Quando la guida e' gia' al livello del cielo migliore misurato dall'Agente
(mediana della baseline auto-calibrata), l'Agente smette automaticamente di
"indurire" le leve Aggressivita' e MinMove verso la reattivita' estrema.
Risultato: meno guida nervosa in cielo buono, RMS piu' stabile. Se le
condizioni peggiorano, l'Agente riprende automaticamente ad agire come prima.
Disattivabile in config.toml con [lever_optimization] enabled = false (torna
al comportamento v2.2).

NOVITA' v2.4 (Seeing Diagnostic Engine - sperimentale, SPENTO di default):
L'Agente puo' ora distinguere la CAUSA del degrado della guida - turbolenza
atmosferica (seeing), sovra-correzione del loop, oppure deriva sistematica -
combinando jitter frame-to-frame, autocorrelazione e HFD, non solo l'RMS.
DI FABBRICA E' SPENTO: il comportamento resta IDENTICO alla v2.3. Sulla
dashboard trovi la card "Seeing Diagnostic Engine" con la diagnosi in tempo
reale (etichetta colorata + fattori). Per provarlo, imposta in config.toml
[diagnostic_engine] enabled = true (modalita' "guardian": la logica v2.3
continua a guidare, il motore ne corregge solo le mosse sbagliate ed e'
fail-safe). Le soglie sono ancora provvisorie: feedback benvenuto sul gruppo.

NOVITA' v2.5 (Recupero MinMove nella banda morta - ATTIVO di default):
Prima, una volta sceso al minimo su cielo buono, il MinMove si "congelava"
e non risaliva piu' quando il cielo peggiorava (vento), a meno di un degrado
molto forte. Ora, quando l'RMS resta sopra la mediana del cielo migliore
misurato (baseline) ma non abbastanza da scattare il caso "seeing degradato",
l'Agente RIALZA gradualmente il MinMove verso una guida piu' morbida, e si
ferma da solo quando l'RMS rientra o quando ammorbidire non aiuta piu'. Il
valore minimo di MinMove resta invariato. E' la correzione di un comportamento
storico, quindi e' ATTIVA di default in modalita' OFF e GUARDIAN (in JITTER
no). Disattivabile in config.toml con [lever_optimization]
minmove_recovery_enabled = false (torna al comportamento v2.4).

NOVITA' v2.6 (Motore di diagnosi del seeing finalmente OPERATIVO):
Il motore che distingue la causa del degrado (turbolenza/sovra-correzione/
deriva) passa da "dormiente" a operativo, e parte gia' attivo in modalita'
GUARDIAN. Quattro miglioramenti:
 - l'HFD della camera di guida (cieco al seeing) non blocca piu' la diagnosi
   SEEING, che ora si basa sui segnali dinamici reali (jitter + RMS);
 - il "riferimento di calma" del jitter si forma sempre e presto (dalla
   miglior prestazione recente), non solo nei rari attimi di cielo perfetto;
 - quel riferimento SOPRAVVIVE al dithering (un dither sposta la stella, non
   l'atmosfera): niente piu' azzeramenti continui;
 - la baseline RMS si forma anche con stelle deboli (SNR basso), non solo a
   stella brillante.
Risultato: l'Agente ora "vede" davvero il seeing e misura nella giusta unita'
(arcsec). Tutto attivo di fabbrica; nulla da configurare.

FEEDBACK / SEGNALAZIONI:
  Community Telegram: {__contact_telegram__}

NOTA: config.toml e' impostato in modalita' LIVE (dry_run=false).

============================================================
 (*) COME INSTALLARE IL PLUGIN NINA (opzionale, consigliato)
============================================================

Il plugin "Adaptive Agent for PHD2 - Dashboard" e' una sola cartella
da copiare dentro la cartella plugin di NINA. Non servono installer
ne' permessi di amministratore. Requisito: NINA 3.2 o successivo.

 1. Chiudi NINA.
 2. In Esplora file incolla nella barra in alto questo indirizzo:
       %LOCALAPPDATA%\\NINA\\Plugins\\3.0.0
    e copiaci dentro la cartella del plugin "Adaptive Agent for PHD2"
    (contiene AdaptiveAgentForPHD2.NinaPlugin.dll). Se Windows chiede
    di sostituire i file, rispondi Si'.
 3. Estrai questo pacchetto dell'Agente nella cartella che preferisci
    (non nei plugin di NINA).
 4. Riapri NINA: pagina Plugin -> "Adaptive Agent for PHD2 - Dashboard"
    -> Settaggi. In "Percorso del launcher dell'Agente (Avvia.bat)"
    premi "Sfoglia..." e scegli Avvia.bat in questa cartella.
 5. In Equipaggiamento -> Monitor di sicurezza scegli
    "Adaptive Agent for PHD2 - Condizioni del Cielo" e connettilo.
 6. Impostato il percorso, l'Agente parte DA SOLO all'avvio di NINA e
    si chiude con grazia alla chiusura, ripristinando i parametri PHD2.
    Il pulsante "Avvia Adaptive Agent" nel pannello resta come riserva.
 7. Nella dashboard deve comparire "Connesso". Il pulsante "Guida" in
    alto a destra spiega il resto (sequenza consigliata, cosa fa
    l'Agente, il monitor del cielo, problemi frequenti), in italiano
    e in inglese.

QUANDO AGGIORNI:
- Se metti l'Agente nuovo in un'altra cartella, il percorso salvato
  punta ancora alla vecchia: torna al passo 4 e riseleziona Avvia.bat.
- Nei plugin di NINA deve restare una sola cartella di questo plugin:
  se ne trovi una vecchia con un altro nome (per esempio
  "AdaptiveAgentForPHD2.NinaPlugin"), cancellala con NINA chiuso.

Se il pannello del plugin resta bianco, installa Microsoft Edge
WebView2 Runtime dal sito Microsoft e riavvia NINA (su Windows 11
c'e' gia').

PER DISINSTALLARLO: chiudi NINA e cancella la cartella del plugin
da %LOCALAPPDATA%\\NINA\\Plugins\\3.0.0.

NOTA: il plugin e' opzionale. La dashboard via browser su
http://localhost:8080 funziona sempre, anche senza plugin.
"""
    with open(final_output / "LEGGIMI_PER_AVVIARE.txt", "w", encoding="utf-8") as f:
        f.write(leggimi_text)

    # 5. Zippa il pacchetto con nome brandizzato §26: Adaptive_Agent_PHD2_v<version>.zip
    print("\n>>> Creo lo ZIP finale...")
    zip_basename = f"Adaptive_Agent_PHD2_v{__version__}"
    shutil.make_archive(str(base_dir / zip_basename), 'zip', final_output)

    print(f"\n[OK] Completato! Il file '{zip_basename}.zip' e' pronto per essere eseguito sul pc.")

if __name__ == "__main__":
    main()
