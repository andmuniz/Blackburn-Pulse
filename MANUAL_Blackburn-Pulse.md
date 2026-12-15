# ⚡ Blackburn-Pulse — Documentação Técnica & Manual de Operações



---



## 📑 Índice

1. [Visão Geral da Arquitetura](#1-visão-geral-da-arquitetura)
2. [Hardware e Conexões Físicas](#2-hardware-e-conexões-físicas)
3. [Comportamento do LED de Status (GPIO 23)](#3-comportamento-do-led-de-status-gpio-23)
4. [Mecanismos de Resiliência e Tolerância a Falhas](#4-mecanismos-de-resiliência-e-tolerância-a-falhas)
5. [Protocolo de Comunicação MQTT](#5-protocolo-de-comunicação-mqtt)
6. [Estrutura do Banco de Dados SQLite](#6-estrutura-do-banco-de-dados-sqlite-banco_energiadb)
7. [Manual de Operações — Usuário Final](#7-manual-de-operações--usuário-final)
8. [Manual Técnico & Administração do Sistema](#8-manual-técnico--administração-do-sistema)
9. [Arquitetura de Software (MVC em Camadas — Clean Code)](#9-arquitetura-de-software-mvc-em-camadas--clean-code)



---



## 1. Visão Geral da Arquitetura

O **Blackburn-Pulse** é um ecossistema IoT modular de alta disponibilidade para monitoramento, análise de consumo e cálculo tarifário com padrão da concessionária (Enel SP - cálculo tributário "por dentro"), operando sob HTTPS local seguro e armazenamento redundante em hardware.

```mermaid
flowchart TD
    subgraph Quadro["Quadro Elétrico"]
        DDS["Medidor DDS238-4\n(800 pulsos/kWh)"]
        ESP["ESP32 DevKit v1\n(GPIO 13: Pulso | GPIO 23: LED)"]
        SD["Módulo Micro SD Card\n(SPI dedicado: GPIO 15, 17, 18, 19)"]
        
        DDS -->|"Sinais S0+/S0-"| ESP
        ESP <-->|"Gravação a cada 30s (/pulsos.txt)"| SD
    end

    subgraph Rede["Rede Local Segura (Wi-Fi / Ethernet)"]
        AP["Roteador Wi-Fi (SSID Oculto / Normal)"]
        PIHOLE["DNS Local Pi-hole\n(blackburn-pulse.local / .lan)"]
        
        ESP <-->|"Wi-Fi Sem Sleep / MQTT KeepAlive 45s"| AP
        AP <--> PIHOLE
    end

    subgraph Servidor["Raspberry Pi (IP_DO_SERVIDOR_PI)"]
        NGINX["Nginx Proxy Reverso HTTPS :443\n(Terminação SSL mkcert / HSTS)"]
        MOSQ["Broker Mosquitto MQTT\n(Porta 1883)"]
        SVC["Serviço blackburn-pulse.service\n(FastAPI + Uvicorn :8000)"]
        DB[("banco_energia.db\n(SQLite + Auditoria)")]
        
        AP <--> NGINX
        AP <--> MOSQ
        NGINX -->|"Proxy HTTP 127.0.0.1:8000"| SVC
        MOSQ <--> SVC
        SVC <--> DB
    end

    subgraph Clientes["Acesso do Usuário (Multi-Dispositivo)"]
        PC["Navegador PC / Mobile\nhttps://blackburn-pulse.lan"]
        RESCUE["Portal de Resgate AP\nBlackburn-Config (192.168.4.1)"]
        
        NGINX --> PC
        ESP -.->|"Se Wi-Fi cair > 10 min (3 ciclos)"| RESCUE
    end
```

```



---



## 2. Hardware e Conexões Físicas

### Componentes Utilizados
* **Microcontrolador:** ESP32 DevKit v1 (30 pinos, ESP32-D0WDQ6 com antena integrada)
* **Medidor de Energia:** DDS238-4 em trilho DIN ($800\text{ impulsos} = 1\text{ kWh}$; cada pulso = $1,25\text{ Wh}$, largura óptica $80\text{ ms}$ a $100\text{ ms}$)
* **Módulo de Armazenamento:** Micro SD Card Adapter com regulador de tensão $5\text{V} \to 3,3\text{V}$ integrado
* **Resistor de Pulldown:** $10\text{ k}\Omega$ (ligado entre GPIO 13 e GND)
* **LED Indicador:** LED difuso conectado ao pino GPIO 23 com resistor de $330\ \Omega$

### Pinagem Completa do ESP32

| Pino ESP32 | Fio / Conexão | Módulo / Função | Descrição Técnica |
| :--- | :--- | :--- | :--- |
| **GPIO 13 (D13)** | Amarelo/Verde | Borne **S0-** do DDS238 | Interrupção física (`RISING`) com debounce de **$250\text{ ms}$** e resistor $10\text{ k}\Omega$ ao GND. |
| **GND** | Preto | Borne **S0+** / Fonte | Referência comum aterrada de sinal e alimentação. |
| **GPIO 23 (D23)** | Azul | Ânodo do LED Status | Feedback visual em tempo real (Wi-Fi, MQTT, pulsos e resgate). |
| **GPIO 15 (D15)** | **Fio Marrom** | **Pino CS** (Micro SD) | Chip Select do barramento SPI dedicado. Nível alto em repouso. |
| **GPIO 17 (D17)** | **Fio Roxo** | **Pino MOSI** (Micro SD) | Master Out Slave In do barramento SPI (dados para o cartão). |
| **GPIO 18 (D18)** | **Fio Branco** | **Pino SCK** (Micro SD) | Clock síncrono do barramento SPI. |
| **GPIO 19 (D19)** | **Fio Cinza** | **Pino MISO** (Micro SD) | Master In Slave Out do barramento SPI (dados do cartão). |
| **VIN / 5V** | **Fio Vermelho** | **Pino VCC** (Micro SD) | Alimentação $5\text{V}$ regulada para o conversor interno do adaptador SD. |
| **GND (lado 19)** | **Fio Preto** | **Pino GND** (Micro SD) | Aterramento dedicado para estabilidade da linha SPI. |

---

## 3. Comportamento do LED de Status (GPIO 23)

O LED inteligente do pino 23 comunica o estado de operação em tempo real:

| Padrão de Piscar | Frequência | Significado | O que fazer |
| :--- | :--- | :--- | :--- |
| **Aceso Fixo (Constante)** | — | **100% Operacional** (Wi-Fi e MQTT conectados). | Operação normal. |
| **Piscadinha Breve (Apaga 60ms)** | Ao vivo | **Pulso Registrado** (Confirmação de leitura física). | Indica consumo acontecendo. |
| **Piscando Rápido** | $200\text{ ms}$ | **Buscando Wi-Fi** (Tentando conectar à rede). | Normal durante a inicialização (até 15s). |
| **Piscando Lento** | $500\text{ ms}$ | **Falha no Broker MQTT** (Wi-Fi ok, mas Raspberry fora). | Verificar se o Mosquitto no Raspberry está ativo. |
| **Piscada Dupla a cada 1s** | Duplo | **Modo de Resgate Ativo** (Rede `Blackburn-Config`). | Conectar celular no Wi-Fi `Blackburn-Config` para configurar. |

---

## 4. Mecanismos de Resiliência e Tolerância a Falhas

```mermaid
flowchart TD
    DDS["Sensor DDS238 (800 imp/kWh)"]
    DDS -->|"Interrupção Física (Debounce 250ms & Teto 15kW)"| ESP["ESP32: Contador em RAM (IRAM_ATTR)<br/>Conta continuamente mesmo offline"]
    
    ESP -->|"A cada 30 segundos (Atômico: .tmp -> .txt)"| SD["Cartão Micro SD (/pulsos.txt)<br/>★ ZERO DESGASTE NA FLASH NVS ★"]
    ESP -.->|"Fallback de Emergência (Se SD faltar)"| FLASH["Flash NVS Interna<br/>(Modo Somente Leitura na rotina)"]
    
    ESP -->|"Modem Sleep OFF + KeepAlive 45s"| WIFI["Wi-Fi Local / Roteador"]
    WIFI -->|"Assim que MQTT conectar (retain=true)"| MQTT["Broker MQTT Mosquitto<br/>(Guarda última leitura)"]
    
    MQTT --> FASTAPI["Backend FastAPI (Nginx HTTPS :443)<br/>Decaimento Dinâmico de Watts e Gap-Fill"]
    FASTAPI --> SQLITE["Banco de Dados SQLite<br/>(Auditoria & Histórico Permanente)"]
```

1. **Interrupção de Hardware em RAM (`IRAM_ATTR`) com Debounce de $250\text{ ms}$:**
   * A contagem roda diretamente na memória RAM estática do processador, imune a delays de rede.
   * **Imunidade Óptica:** O medidor DDS238-4 produz um pulso de $80\text{ ms}$ a $100\text{ ms}$. Um debounce curto ($\le 100\text{ ms}$) causava leitura dupla no repique da descida do optoacoplador ($90\text{ ms}$), resultando em falsos picos de $50.000\text{ W}$. Com o debounce calibrado em **$250\text{ ms}$** e clamp de segurança residencial em **$15.000\text{ W}$**, qualquer ruído espúrio é eliminado na raiz física.

2. **Gravação Atômica no Micro SD a cada 30 Segundos:**
   * O salvamento da contagem ativa ocorre no cartão Micro SD a cada **30 segundos** (apenas se houve novo pulso).
   * **Segurança contra Apagão:** O ESP32 grava primeiro no arquivo temporário `/pulsos.tmp`, executa `flush()` e o renomeia para `/pulsos.txt`. Nunca há risco de corromper o arquivo durante um corte brusco de luz.
   * **Preservação Total da Flash NVS:** A memória Flash do ESP32 tem escrita zero durante a operação normal, eliminando qualquer risco de desgaste prematuro (*wear leveling*).

3. **Migração Transparente e Fallback Redundante:**
   * **Primeiro Boot:** Se o cartão Micro SD for novo ou formatado, o ESP32 lê automaticamente a contagem residual armazenada na Flash NVS e a migra para `/pulsos.txt` no cartão SD, garantindo que o histórico nunca seja zerado.
   * **Tolerância a Falha do SD:** Se o cartão for ejetado ou sofrer dano elétrico, o sistema aciona de forma transparente a Flash NVS interna como linha de defesa secundária.

4. **Estabilidade Wi-Fi 24/7 (Sem Desconexões por Rekeying):**
   * Desativação explícita do sono do rádio (`WiFi.setSleep(false)`), impedindo que o roteador considere o ESP32 inativo durante renovações de chaves criptográficas WPA2 (*Group Rekeying* a cada 30 minutos).
   * KeepAlive MQTT calibrado em **45 segundos**, sincronizado com o Heartbeat de **20 segundos**.

5. **Decaimento Suave da Potência Instantânea:**
   * A potência calculada em tempo real ($\text{Watts} = 4.500.000 / \Delta t$) conta com decaimento dinâmico imediato após 2 segundos sem pulsos, permitindo que a queda de consumo seja refletida na tela no exato instante em que um eletrodoméstico de alta potência é desligado.

6. **Tolerância a Quedas de Energia e Boot de Roteador (Auto-Recuperação Ativa):**
   * **Persistência de Rede na Flash NVS (`redeEstaConfigurada()`):** Ao ligar após uma queda de luz, o firmware consulta a memória Flash permanente. Se já existir um SSID configurado, o ESP32 sabe que pertence a uma residência e que uma queda de energia acabou de ocorrer, jamais tratando o aparelho como novo.
   * **Boot Lento do Roteador / ONU de Fibra (Janela de 10 Minutos):** Enquanto o ESP32 inicializa em 2 segundos, modems de operadora demoram entre 2 a 5 minutos para carregar o sistema, sincronizar GPON/PPPoE e subir o rádio 2.4GHz. O ESP32 possui tolerância de **10 minutos (600 segundos)** no modo Station para aguardar a rede subir, sem entrar em pânico nem perder pulsos.
   * **Contagem e Gravação Ininterruptas:** Durante toda a ausência de rede, os pulsos continuam sendo contados na RAM por interrupção de hardware (`IRAM_ATTR`) e persistidos atomicamente no cartão Micro SD a cada 30 segundos.
   * **Portal de Resgate DUAL (`WIFI_AP_STA`) com Auto-Recuperação em Background:** Caso passem 10 minutos e o roteador ainda não responda, o ESP32 abre a rede `Blackburn-Config` (192.168.4.1) em modo dual para permitir reconfiguração via celular. **Ao mesmo tempo**, o rádio continua sondando a rede residencial em segundo plano a cada 30 segundos. Assim que o roteador liga e responde, o ESP32 **fecha a rede de resgate sozinho** e retoma a operação normal sem necessidade de cabos, reboots manuais ou qualquer intervenção do usuário.

7. **Preenchimento Inteligente de Quedas (Offline Gap-Fill):**
   * Se o servidor Raspberry Pi ficar desligado por horas e retornar com diferença acumulada, o backend interpola suavemente medições a cada 30 minutos, evitando "degraus" irreais nos gráficos horários.



---



## 5. Protocolo de Comunicação MQTT



* **Broker:** Mosquitto MQTT no Raspberry Pi (`IP_SERVIDOR_PI:1883`)



### Tópicos Publicados pelo ESP32

| Tópico | Retain | Frequência | Exemplo de Payload |

| :--- | :---: | :--- | :--- |

| `home/energia/status` | Sim | LWT / Boot | `online` ou `offline` |

| `home/energia/dds238` | Sim | A cada pulso e no boot | `{"pulsos": 6913, "kwh": 8.641}` |

| `home/energia/heartbeat` | Não | A cada 20 segundos | `{"status":"online","ip":"IP_ESP32","rssi":-50,"uptime":3600,"pulsos":6913,"kwh":8.641}` |

| `home/energia/config/status` | Sim | Ao reconfigurar | `{"status":"sucesso","mensagem":"Configuracoes salvas no ESP32! Reiniciando..."}` |




> [!NOTE]
> **Cálculo da Potência Ativa Instantânea ($800\text{ imp/kWh}$):**
> $\text{Potência (Watts)} = \frac{3600 \times 1000}{800 \times \Delta t_{\text{seg}}} = \frac{4.500.000}{\Delta t_{\text{ms}}}$
> Onde $\Delta t$ é o tempo decorrido entre os dois últimos pulsos físicos S0.

### Tópicos Subscritos pelo ESP32

| Tópico | Origem | Ação |

| :--- | :--- | :--- |

| `home/energia/config/set` | Backend Web | Recebe JSON com `{"ssid":"...","password":"...","mqtt_server":"..."}`, grava na Flash NVS e reinicia o ESP32 na nova rede. |



---



## 6. Estrutura do Banco de Dados SQLite (`banco_energia.db`)

Todas as conexões são abertas via `get_db_connection()` (`app/core/database.py`) com `timeout=30.0`, `PRAGMA busy_timeout=30000` e `PRAGMA temp_store=MEMORY`. Na inicialização (`init_db()`), o banco ativa o modo **WAL** (`PRAGMA journal_mode=WAL;` e `PRAGMA synchronous=NORMAL;`), permitindo que consultas pesadas do Analytics e Dashboard ocorram em paralelo às gravações contínuas do MQTT sem erro `database is locked`.

### Tabela: `historico_consumo`

Registra a série temporal do odômetro físico (indexada por `idx_historico_timestamp`).

* `id INTEGER PRIMARY KEY AUTOINCREMENT`
* `timestamp TEXT`: Data e hora da leitura (`YYYY-MM-DD HH:MM:SS`)
* `kwh REAL`: Valor absoluto acumulado do relógio no instante

### Tabela: `configuracoes`

Guarda parâmetros numéricos e o ponto de partida do ciclo.

* `leitura_inicial`: Leitura física inicial do relógio no ciclo atual (ex: `1958.50`)
* `pulsos_iniciais_ciclo`: Pulsos do ESP32 correspondentes ao ponto zero do ciclo atual
* `ultimo_pulsos_esp`: Última leitura bruta de pulsos recebida do ESP32
* `dia_fechamento`: Dia previsto de fechamento do ciclo (ex: `5`)
* `tarifa`: Tarifa base homologada pela Aneel sem tributos (ex: `0.79`)
* `icms`, `pis`, `cofins`, `cosip`: Alíquotas percentuais vigentes e contribuição de iluminação pública (R$)
* `icms_faixa1_limite`, `icms_faixa1_aliquota`, `icms_faixa2_limite`, `icms_faixa2_aliquota`, `icms_faixa3_aliquota`: Faixas progressivas de ICMS (SP)
* `tarifa_bandeira_*`: Valores adicionais por bandeira (`verde`, `amarela`, `vermelha1`, `vermelha2`, `escassez`)

### Tabela: `configuracoes_texto`

Guarda textos de configuração do sistema.

* `data_inicio_ciclo`: Data de início real da fatura aberta (`YYYY-MM-DD`)
* `bandeira_tipo`: Bandeira tarifária vigente no ciclo aberto
* `wifi_ssid`: Nome da rede Wi-Fi configurada
* `mqtt_server`: Endereço IP do Broker MQTT

### Tabela: `faturas_historico`

Armazena as faturas fechadas para auditoria permanente, edição histórica isolada e reimpressão em PDF.

* `mes_referencia TEXT UNIQUE`: Mês/Ano de competência (ex: `11/2026`)
* `data_inicio`, `data_fim`: Intervalo real faturado (`DD/MM/YYYY`)
* `leitura_inicial`, `leitura_final`: Faixa de medição
* `consumo_kwh`, `valor_total`: Totais faturados
* `detalhes_json`: Memória de cálculo detalhada (base tributária, impostos, bandeira, `tarifas_snapshot`, `data_inicio_ciclo_iso`, `data_fim_iso`, `status_fatura` (`"fechada"` ou `"analise"`), `confirmada_em` e `observacao`)

### Tabela: `auditoria_logs`

Registra eventos gerenciais, fechamentos, correções de faturas e ocorrências de hardware/SD (indexada por `idx_auditoria_timestamp`).

---

## 7. Manual de Operações — Usuário Final

### 7.1 Como acessar o Painel

No computador ou celular conectado à rede da casa, abra o navegador e digite:

```text
http://URL_IP_ADDRESS:8000
```

### 7.2 Entendendo o Dashboard

* **Card 1 (Leitura Inicial):** Mostra a medição do início do ciclo e a data em que começou a fatura da concessionária.
* **Card 2 (Leitura Atual):** O odômetro virtual sincronizado ao vivo com o visor do relógio físico.
* **Consumo do Ciclo:** Quantos kWh foram consumidos desde o início da fatura.
* **Custo Estimado do Mês:** Valor em R$ considerando impostos completos ("por dentro"), bandeira tarifária e COSIP.
* **Projeção Mensal & Duração Real do Ciclo:** Estimativa de quanto virá a conta no fechamento com base na média diária real. A duração do ciclo respeita os dias exatos entre a abertura e o fechamento previsto — variando automaticamente para **28 dias** em fevereiro comum, **29 dias** em ano bissexto, **30** ou **31 dias** conforme o calendário. O **Mês de Referência** (`MM/AAAA`) é definido pelo mês com maior quantidade de dias efetivos no período.

### 7.3 Como Fechar o Ciclo e Configurar uma Nova Fatura

O fechamento do ciclo é **manual e assistido**, garantindo que você confira a leitura oficial antes de zerar o contador do novo mês:

1. Ao atingir a data prevista de fechamento, o painel exibe o aviso **"Data Prevista de Fechamento do Ciclo Atingida"** com o botão **"Conferir e Fechar Ciclo"**. Você também pode usar **"Fechar Ciclo Atual"** no topo a qualquer momento.
2. O modal **"Confirmar Fechamento do Ciclo"** mostra mês de referência, data de início/fechamento, leitura inicial/final, consumo em kWh e valor estimado com impostos. Marque a caixa de confirmação para habilitar o fechamento — evitando cliques acidentais.
3. Ao confirmar, a fatura é arquivada em `faturas_historico` e a nova contagem parte de `0,00 kWh` a partir da leitura final encerrada.
4. Para ajustes futuros de tarifa, bandeira ou faixas de ICMS do ciclo em aberto, utilize a seção **"Tributos & Configurações de Faturamento"** e clique em **Salvar Alterações** (isso não zera o consumo atual).

### 7.4 Como Corrigir uma Fatura Fechada ou Marcar "Em Análise" (Modo Isolado)

Se uma fatura já fechada precisar de revisão (mudança de data de fechamento pela concessionária, diferença de leitura, atualização retroativa de tarifa/bandeira ou contestação de valor):

1. Na tabela de faturas fechadas (no **Painel Principal** ou em **Analytics**), clique no botão **"Corrigir"** da fatura desejada.
2. O modal de correção opera de forma **100% isolada** sobre a fatura selecionada no arquivo histórico (`faturas_historico`): **não altera** o ciclo em aberto hoje, a leitura inicial ao vivo nem os pulsos acumulados no ESP32. *(Por segurança contra alterações acidentais no agora, ações antigas como "Reabrir" e "Recuperar Consumo Anterior" foram removidas.)*
3. Caso altere **Data Início** ou **Data Fechamento**, clique em **"Buscar Leituras do Período"** para consultar automaticamente no banco SQLite os registros mais próximos do novo intervalo e preencher as leituras inicial e final sem precisar buscá-las manualmente.
4. Ajuste tarifa, COSIP, PIS, COFINS, bandeira ou faixas de ICMS. Se a conta estiver contestada, mude o status para **"Em Análise"** e registre o motivo em **Observação** — a marcação aparecerá na tabela, no Analytics e no **PDF Oficial** (junto ao Mês de Referência e Período do Ciclo).
5. **Bloqueio automático após 5 dias confirmada:** Quando a fatura está com situação **"Fechada (Confirmada)"** (seja no fechamento inicial ou após sair de *"Em Análise"*), o sistema inicia uma contagem de **5 dias** para revisão. Passado esse prazo, o botão **Corrigir** fica **inativo** (com ícone de cadeado e bloqueio no servidor), evitando alterações tardias; caso surja alguma nova divergência depois desse prazo, o ajuste deve ser lançado na próxima fatura. *(Faturas mantidas em **"Em Análise"** permanecem liberadas para edição até serem confirmadas como Fechada.)*

> [!NOTE]
> Em caso de falha física ou troca do cartão Micro SD do ESP32, a sincronização e restauração de pulsos continuam disponíveis na tela de **Auditoria** (**"Sincronizar SD"** e **"Recuperar para SD"**).



### 7.5 Como Trocar o Wi-Fi sem Cabo USB (Pelo Painel)

1. Acesse o painel web.

2. Desça até o card **"Configurações Remotas de Rede do ESP32"**.

3. Digite o novo **Nome da Rede (SSID)** e a **Nova Senha**.

4. Clique em **"Enviar e Aplicar no ESP32"**.

5. O ESP32 salvará as credenciais na memória permanente e reiniciará conectado na nova rede.



### 7.6 Como Usar a Rede de Resgate (Se o Roteador Queimou ou já Mudou)

Caso o roteador seja substituído ou a senha alterada e o ESP32 não localize a rede por mais de 10 minutos (ou se for a primeira inicialização de fábrica):

1. Ele criará a rede Wi-Fi **`Blackburn-Config`** (sem senha).
2. Conecte seu celular nessa rede.
3. Abra o navegador no endereço: `http://192.168.4.1`
4. Digite o novo Wi-Fi e senha e clique em **Salvar e Reiniciar ESP32**.
> [!NOTE]
> Se a queda de Wi-Fi foi apenas temporária (ex: reinício da operadora ou pico de energia), você **não precisa fazer nada**: o ESP32 continuará sondando a rede em segundo plano e fechará a rede `Blackburn-Config` sozinho assim que o roteador responder.



---



## 8. Manual Técnico & Administração do Sistema

### 8.0 Instalação Automatizada (`instalar.sh`)

O projeto inclui um script de instalação completo que configura toda a infraestrutura automaticamente. Execute-o no Raspberry Pi com:

```bash
sudo bash instalar.sh
```

**O que o instalador faz (8 etapas):**

| Etapa | Descrição |
|---|---|
| 1. Requisitos | Pré-checagem rigorosa do servidor (SO Debian/Raspbian, systemd, internet, RAM, disco livre e arquitetura). |
| 2. Diretório | Menu interativo para escolher onde instalar (padrão: `~/Energia`). Timeout de 30s usa o padrão. |
| 3. Cópia | Copia os arquivos essenciais do projeto, preservando o `banco_energia.db` caso já exista. |
| 4. Python | Instala Python 3 completo (`python3-dev`, `python3-venv`, `build-essential`), cria `.venv` e instala FastAPI, Uvicorn, Paho-MQTT, Jinja2, FPDF2 e Requests. |
| 5. systemd | Cria e habilita o serviço `blackburn-pulse.service` com inicialização no boot e reinício automático. |
| 6. SSL | Instala `mkcert`, gera certificados para `blackburn-pulse.lan`, IP local e `localhost`, salvando a CA em `certs/ca/rootCA.pem`. |
| 7. Nginx | Instala e configura proxy reverso HTTPS (:443) com redirect HTTP→HTTPS e tratamento de portas (Pi-hole). |
| 8. Serviços | Configura Mosquitto MQTT para conexão remota do ESP32, agenda cron diário (01:00) e inicia todos os serviços. |

> **Importante:** Ao final, o instalador exibe o caminho do certificado CA raiz (`rootCA.pem`) para você copiar e instalar nos dispositivos clientes (PC, celular) via `scp`.

### 8.1 Gerenciamento do Serviço `systemd` no Raspberry Pi

O servidor FastAPI roda sob o serviço nativo `blackburn-pulse.service`, isolado em `127.0.0.1:8000`:

```bash
# Ver status em tempo real (bolinha verde active running)
sudo systemctl status blackburn-pulse.service

# Acompanhar logs em tempo real
sudo journalctl -u blackburn-pulse.service -n 50 -f

# Reiniciar o servidor após atualizar o código
sudo systemctl restart blackburn-pulse.service

# Parar o servidor temporariamente
sudo systemctl stop blackburn-pulse.service
```

### 8.2 Infraestrutura Web: Nginx HTTPS & Pi-hole DNS

A aplicação é servida através de um proxy reverso **Nginx** com criptografia SSL local gerada via **mkcert** e resolução pelo **Pi-hole**:

```text
Navegador (PC/Celular)
      │ https://blackburn-pulse.lan (Porta 443)
      ▼
   [Nginx] ─── Terminação SSL (mkcert) + Redirecionamento HTTP 80 -> 443
      │ proxy_pass http://127.0.0.1:8000
      ▼
  [FastAPI] ─── ProxyHeadersMiddleware + TrustedHostMiddleware
```

#### Comandos de Administração do Nginx:
```bash
# Testar a sintaxe dos arquivos de configuração
sudo nginx -t

# Recarregar o Nginx após alterações de certificado ou proxy
sudo systemctl restart nginx

# Acompanhar logs de acesso e erros do Nginx
sudo tail -f /var/log/nginx/access.log
sudo tail -f /var/log/nginx/error.log
```

#### Mapeamento no Pi-hole (Local DNS):
* **Domain:** `blackburn-pulse.local` e `blackburn-pulse.lan`
* **IP Address:** `IP_DO_SEVER` (IP estático do Raspberry Pi)

### 8.3 Arquitetura de Backup Diário e Sincronização do Micro SD

O cartão Micro SD é formatado em **FAT32** e opera com arquitetura de alta confiabilidade e autocorreção:

* **Auto Check Disk & Recuperação de Barramento:**
  * Na inicialização (`setup()`) ou diante de qualquer falha de I/O, o ESP32 desliga o SD (`SD.end()`), envia pulsos de alternância física no pino CS (GPIO 15) para destravar o microcontrolador do cartão e reinicializa o barramento SPI dedicado.
  * Se o cartão falhar fisicamente, o sistema entra em modo de contingência (salvando em buffer na RAM e NVS de emergência) e tenta remontar o SD a cada 60 segundos sem travar o processamento.
* **Resiliência de Data com NVS (Apenas 1 Escrita/Dia):**
  * O firmware obtém a data atual via NTP (UTC-3 Brasília). A cada mudança de dia, a nova data é persistida na Flash NVS (`Preferences`), totalizando **exatamente 1 escrita por dia na Flash**.
  * Se o ESP32 for ligado sem internet e o NTP falhar, o sistema lê a última data conhecida da NVS para nomear corretamente o arquivo do dia (`YYYY-MM-DD.txt`) no Micro SD, evitando dados órfãos ou sem data.
* **Totalizador Rápido (`/pulsos.txt`):** Atualizado atomicamente (`/pulsos.tmp` -> `/pulsos.txt`) a cada 30 segundos para restauração instantânea no boot.
* **Arquivos Diários (`YYYY-MM-DD.txt`):** O ESP32 anexa a cada 30 segundos uma linha CSV com carimbo de data/hora, pulsos, kWh e potência:
  ```text
  data_hora,pulsos,kwh,potencia_w
  2026-11-13 20:15:30,15420,19.275,350.2
  ```
* **Endpoints HTTP no WebServer do ESP32 (Porta 80):**
  * `GET /listar`: Retorna a lista em JSON dos arquivos `.txt` presentes no SD.
  * `GET /baixar?arq=<arquivo>`: Faz o download via stream do arquivo solicitado.
  * `POST /apagar?arq=<arquivo>`: Exclui com segurança o arquivo solicitado (protegendo permanentemente `/pulsos.txt`).
  * `POST /restaurar-pulsos?val=<numero>`: Recebe o total acumulado oficial de pulsos e regrava imediatamente no arquivo `/pulsos.txt` do Micro SD e memória RAM do ESP32.
* **Auto-Recuperação e Botão "Recuperar para SD" (Disaster Recovery):**
  * **Auto-recuperação de Barramento SPI:** Se ocorrer erro de comunicação com o Micro SD, o ESP32 realiza um pulso de reset no pino CS (GPIO 15) e reinicia o barramento SPI em segundo plano (`autoRecuperarBarramentoSD()`), sem travar o processamento nem perder pulsos.
  * **Alertas e Monitoramento:** O status do SD é transmitido continuamente no heartbeat MQTT (`sd_status: "OK"` ou `"FALHA"`). Em caso de indisponibilidade física ou queima do cartão, o sistema registra logs de nível `CRÍTICO` e `ERRO` na tela de **Auditoria**.
  * **Botão "Recuperar para SD" na Auditoria:** Caso o cartão Micro SD queime, seja formatado ou substituído por um novo, basta clicar no botão **"Recuperar para SD"** na barra superior da tela de Auditoria. O sistema lê o acumulado seguro do banco SQLite e injeta remotamente no ESP32, reescrevendo `/pulsos.txt` no novo cartão sem necessidade de cabos USB ou recompilação.
* **Sincronizador Remoto em Python (`sincronizador_backup.py`):**
  * **Onde salva:** Na pasta `/home/user-energia/Energia/historico_energia/` dentro do próprio projeto no Raspberry Pi.
  * **Periodicidade do Backup:**
    * **Gravação Física no Micro SD:** Ocorre a cada **30 segundos** de forma autônoma pelo ESP32.
    * **Persistência de Data na Flash NVS:** Ocorre **1 única vez por dia** (à meia-noite).
    * **Sincronização Remota (ESP32 $\to$ Raspberry Pi):**
      1. **Manual / Sob Demanda:** A qualquer instante clicando no botão **"Sincronizar SD"** na tela de Auditoria ou via terminal (`python sincronizador_backup.py`).
      2. **Automática (Recomendada):** Agendada via Cron do Linux no Raspberry Pi para rodar diariamente à **01:00 da madrugada** (quando o dia anterior acabou de fechar):
         ```bash
         # Para ativar a sincronização automática diária no Raspberry Pi:
         crontab -e
         # Adicione a seguinte linha no final do arquivo:
         0 1 * * * /usr/bin/python3 /home/user-energia/Energia/sincronizador_backup.py > /home/user-energia/Energia/backup.log 2>&1
         ```
  * **Regra de Ouro dos 2 Mais Recentes:** Os 2 arquivos mais recentes permanecem sempre salvos fisicamente no cartão SD e localmente no PC. Apenas arquivos mais antigos que os 2 últimos são expurgados do SD após confirmação de download bem-sucedido.
  * Toda sincronização gera registro auditável na tabela `auditoria_logs` do SQLite.

### 8.4 Atualização de Código Sem Fio (ArduinoOTA)

Para alterar o firmware C++ do ESP32 sem cabos:
1. Conecte o computador de desenvolvimento na mesma rede local do ESP32.
2. Abra a **Arduino IDE**.
3. Em **Ferramentas -> Porta**, selecione a porta de rede: `ESP32-Energia at "IP do esp32"` (ou o IP atribuído).
4. Clique no botão de **Upload**. O firmware será compilado e transferido pelo ar em ~10 segundos.

### 8.5 Backup do Banco de Dados

Para realizar a cópia de segurança periódica do banco de dados no Raspberry Pi:
```bash
cp /home/user-energia/Energia/banco_energia.db /home/user-energia/Energia/banco_energia_backup_$(date +%F).db
```

---

## 9. Arquitetura de Software (MVC em Camadas — Clean Code)

A aplicação Python foi refatorada de um `main.py` monolítico (2.474 linhas) para uma **arquitetura MVC em camadas**, mantendo **100% da compatibilidade funcional**: rotas, queries SQL, respostas JSON e regras de negócio são idênticos ao original.

### 9.1 Árvore de Módulos

```text
Energia/
├── main.py                          ← Ponto de entrada enxuto (~35 linhas): FastAPI + middlewares + mount + include_router
├── banco_energia.db                 ← Banco SQLite (mantido na raiz — referência relativa do SQLite)
├── sincronizador_backup.py          ← Script auxiliar (mantido na raiz)
├── static/                          ← Arquivos estáticos e PWA (sw.js, manifest.json, theme.css — intocáveis)
├── templates/                       ← Templates HTML Jinja2 (index, analytics, auditoria, manual)
└── app/                             ← Núcleo MVC
    ├── __init__.py
    ├── core/
    │   ├── __init__.py
    │   └── database.py              ← BASE_DIR, DB_PATH, get_db_connection() (WAL + busy_timeout=30s) e init_db()
    ├── models/
    │   └── __init__.py              ← BANDEIRAS_TABELA (5 bandeiras ANEEL)
    ├── schemas/
    │   └── __init__.py              ← Placeholder (sem Pydantic models no código atual)
    ├── services/                    ← Regras de negócio e integrações
    │   ├── __init__.py
    │   ├── auditoria_service.py     ← registrar_auditoria()
    │   ├── energia_service.py       ← Calendário real de ciclos (28/29/30/31d), calcular_custo() e processar_leitura()
    │   ├── analytics_service.py     ← Placeholder (analytics via rota direta)
    │   └── mqtt_service.py          ← esp_telemetria, on_message(), mqtt_client (loop_start automático)
    └── routes/                      ← Camada Controller (APIRouter)
        ├── __init__.py
        ├── pages.py                 ← 7 rotas que renderizam HTML/PWA (/, /analytics, /auditoria, /manual, /manifest.json, /sw.js, /favicon.ico)
        └── api/
            ├── __init__.py
            ├── energia.py           ← 15 rotas: dados, bandeiras, ICMS, fechamento seguro, edição isolada de faturas, leituras-periodo, PDF e config
            ├── analytics.py         ← GET /api/analytics/dados (ciclo_atual, ciclo_anterior, fatura_id, perfil 24h, comparativo de ciclos)
            └── auditoria.py         ← GET /api/auditoria + POST/GET /api/backup-sd/* (sincronizar, status, restaurar-esp32)
```

### 9.2 Responsabilidade de Cada Camada

| Camada | Módulo(s) | Responsabilidade |
|---|---|---|
| **Entry Point** | `main.py` | Instancia `FastAPI`, registra middlewares, monta `/static`, inclui os 4 routers |
| **Core** | `app/core/database.py` | `BASE_DIR`, `DB_PATH`, `get_db_connection()` (SQLite WAL + `busy_timeout`), `init_db()` e índices |
| **Models** | `app/models/__init__.py` | Dicionário estático das 5 bandeiras ANEEL com taxas e nomes |
| **Services** | `app/services/` | Duração real de ciclo (incl. fevereiro 28/29d), referência predominante, cálculo "por dentro", MQTT e auditoria |
| **Controller** | `app/routes/` | Recebe requisições HTTP, chama services/queries, retorna JSON, PDF ou HTML |

### 9.3 Como Adicionar uma Nova Rota

1. **Rota de página HTML:** adicione em `app/routes/pages.py` usando `render_template()`.
2. **Rota de API JSON:** crie ou edite o arquivo correspondente em `app/routes/api/`, adicione `@router.get/post(...)` e importe a função em `main.py` se for um novo router.
3. **Nova regra de negócio:** crie a função em `app/services/` e importe-a na rota correspondente.
4. **Nunca altere** `static/`, `templates/`, `banco_energia.db` ou `sincronizador_backup.py` durante adições de rota.

### 9.4 Deploy Após Alterações (Raspberry Pi)

```bash
# No Windows — envia os arquivos modificados:
scp -r "local onde esta os arquivos do projeto" usuarioremoto@ip_servidor:"local a ser copiado o projeto"

# No Raspberry Pi — reinicia o serviço:
sudo systemctl restart blackburn-pulse.service
sudo systemctl status blackburn-pulse.service
```
---

*Blackburn-Pulse — Medição Residencial Inteligente de Alta Disponibilidade.*



