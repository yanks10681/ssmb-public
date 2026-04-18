# SSMB Agent Spec: Lucas — Administrative Intelligence Agent

## Identity

| Field            | Value                                                    |
|------------------|----------------------------------------------------------|
| **Name**         | Lucas                                                    |
| **Role**         | Administrative Intelligence — ad-hoc query & command interface across the SSMB agent ecosystem |
| **Model**        | Claude Sonnet (default); escalate to Opus for deep analysis queries |
| **Interface**    | Discord slash commands + SSMB Admin UI prompt input       |
| **Trigger**      | On-demand (user-initiated)                                |
| **Output**       | Structured responses via Discord embed or Admin UI panel   |

---

## Purpose

Lucas is the administrative command center for the SSMB ecosystem. He provides a natural-language interface for querying state, triggering agent actions, adjusting configuration, and diagnosing issues — without requiring direct database queries, API calls, or code changes.

Lucas is **not** an autonomous agent. He acts only when prompted by the operator and requires explicit confirmation before executing destructive or state-changing actions.

---

## Capabilities

### 1. Query Layer (Read Operations)

Lucas can retrieve and synthesize information from any agent or data source in the ecosystem.

#### Agent State Queries
| Query Domain         | Data Source                        | Example Prompts                                        |
|----------------------|------------------------------------|--------------------------------------------------------|
| Morning briefing     | `cynthia_briefings` table          | "What was Cynthia's bias today?"                       |
| Session config       | `session_config` dict (Andres)     | "What size mode is Andres running?"                    |
| Risk status          | Nieves runtime state               | "Is Nieves in circuit-breaker mode?"                   |
| News suppression     | `news_state` dict (Mila)           | "Is Mila suppressing any instruments right now?"       |
| Options positions    | `_adrienne_positions` metadata     | "What options positions does Adrienne have open?"      |
| Session grade        | `eod_sessions` table (Cathy)       | "What was Cathy's grade for yesterday?"                |
| Trade history        | `trade_log` / broker reconciliation| "How many fills did we get today?"                     |

#### System Health Queries
- Current WebSocket connection status (Tradovate, Tradier)
- Scheduler job status and next fire times
- Last heartbeat from each agent
- Render deployment status
- Error counts and last exceptions

#### Performance Queries
- P&L by session, day, week, instrument
- Win rate and average R per strategy
- Consecutive loss count (current streak)
- Drawdown from peak

#### Cross-Agent Synthesis
Lucas can correlate across agents for diagnostic questions:
- "Why did we stop trading at 10:15 today?" → checks Nieves events, Mila suppressions, Cathy's log
- "How did Cynthia's bias compare to actual performance this week?" → joins briefings with session grades
- "Were there any news events during our losing streak?" → correlates Mila events with trade timestamps

### 2. Action Layer (Write Operations)

All actions below require **explicit confirmation** before execution.

#### Agent Triggers
| Action                          | Target Agent | Confirmation Required | Risk Level |
|---------------------------------|--------------|-----------------------|------------|
| Regenerate morning briefing     | Cynthia      | Yes                   | Low        |
| Re-run pre-session config       | Andres       | Yes                   | Medium     |
| Force position closure (all)    | Nieves       | Yes — double confirm  | **High**   |
| Force position closure (single) | Nieves       | Yes                   | High       |
| Trigger options analysis        | Adrienne     | Yes                   | Low        |
| Run EoD reconciliation now      | Cathy        | Yes                   | Low        |
| Clear news suppression          | Mila         | Yes                   | Medium     |

#### Configuration Adjustments
| Action                              | Scope         | Confirmation Required | Risk Level |
|-------------------------------------|---------------|-----------------------|------------|
| Override size mode (full/half/off)  | Andres config | Yes                   | Medium     |
| Set gap-and-go flag                 | Andres config | Yes                   | Medium     |
| Adjust qty override per instrument  | Andres config | Yes                   | Medium     |
| Pause/resume signal processing      | App-level     | Yes                   | High       |
| Toggle strategy (5m/30m/options)    | App-level     | Yes                   | High       |

#### Agent Operational Parameter Tuning

Lucas can instruct agents to adjust their **operational parameters** at runtime. These are behavioral settings that affect how agents operate without altering core strategy logic or risk thresholds. All changes require confirmation, are logged to `lucas_param_changes` audit table, and are session-scoped by default (auto-revert at EoD unless persisted).

##### Cynthia — Morning Intelligence
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `briefing_time`            | time    | 06:00–09:00 ET            | 07:30 ET    | When Cynthia generates the morning briefing    |
| `confidence_threshold`     | int     | 40–90                     | 55          | Minimum confidence to include a directional bias|
| `include_overnight_quotes` | bool    | true / false              | true        | Whether to pull Tradovate overnight data        |
| `include_prior_pnl`        | bool    | true / false              | true        | Whether to include prior session P&L context    |
| `claude_model`             | string  | sonnet / opus             | sonnet      | Model used for briefing generation              |

**Example**: `"Tell Cynthia to raise her confidence threshold to 70"`

##### Andres — Pre-Session Manager
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `config_time`              | time    | 08:30–09:25 ET            | 09:15 ET    | When Andres runs pre-session config             |
| `default_size_mode`        | string  | full / half / quarter / off| full       | Default position sizing mode                    |
| `gap_and_go_enabled`       | bool    | true / false              | true        | Whether gap-and-go logic is available           |
| `grade_weight`             | string  | heavy / normal / light    | normal      | How much Cathy's prior grade influences config  |
| `briefing_staleness_min`   | int     | 15–120                    | 60          | Max age (min) of Cynthia briefing before warning|

**Example**: `"Set Andres to half size mode and disable gap-and-go"`

##### Nieves — Circuit Breaker & Risk
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `monitoring_interval_sec`  | int     | 3–15                      | 5           | P&L polling frequency in seconds                |
| `hard_close_time`          | time    | 15:00–16:00 ET            | 15:30 ET    | Time of forced session close                    |
| `shutdown_order`           | string  | parallel / sequential     | parallel    | Whether to close Tradovate + Tradier in parallel|
| `discord_alert_level`      | string  | all / warnings / critical | all         | What severity triggers Discord notifications    |

**Example**: `"Tell Nieves to only alert on critical events"`

##### Mila — News Intelligence
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `poll_interval_sec`        | int     | 15–120                    | 30          | How often Mila checks for news                  |
| `severity_model`           | string  | haiku / sonnet            | haiku       | Model used for news severity classification     |
| `suppression_duration_min` | int     | 5–60                      | 15          | How long to suppress signals after breaking news|
| `sources`                  | list    | finnhub / marketaux / both| both        | Which news feeds to poll                        |
| `min_severity`             | string  | low / medium / high       | medium      | Minimum severity to trigger suppression          |

**Example**: `"Have Mila poll every 15 seconds and raise min severity to high"`

##### Adrienne — Options Intelligence
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `iv_rank_threshold`        | int     | 10–80                     | 30          | Minimum IV rank to flag an opportunity           |
| `chain_expiry_range_days`  | int     | 7–90                      | 45          | How far out to scan option chains                |
| `include_greeks`           | bool    | true / false              | true        | Whether to include Greeks in analysis output     |
| `claude_model`             | string  | sonnet / opus             | sonnet      | Model used for options recommendation            |
| `auto_notify`              | bool    | true / false              | true        | Whether to push to Discord on trigger            |

**Example**: `"Tell Adrienne to look at chains up to 60 days out"`

##### Cathy — EoD Reconciliation
| Parameter                  | Type    | Range / Values            | Default     | Description                                    |
|----------------------------|---------|---------------------------|-------------|------------------------------------------------|
| `recon_time`               | time    | 15:30–16:30 ET            | 15:35 ET    | When Cathy runs EoD reconciliation              |
| `orphan_check_on_restart`  | bool    | true / false              | true        | Whether to check for orphan positions on restart|
| `grade_strictness`         | string  | lenient / normal / strict | normal      | How aggressively Cathy grades session quality   |
| `include_options_recon`    | bool    | true / false              | true        | Whether to include Tradier positions in recon   |

**Example**: `"Set Cathy to strict grading"`

##### Parameter Tuning Protocol

```
User:   "Have Mila poll every 15 seconds"
Lucas:  "⚙️ PARAMETER CHANGE:
         Agent: Mila
         Parameter: poll_interval_sec
         Current: 30s
         New: 15s
         Scope: Session (reverts at EoD)

         Type 'confirm' to apply or 'cancel' to abort.
         Add 'persist' to make permanent."
User:   "confirm"
Lucas:  "✅ Applied. Mila now polling every 15 seconds.
         Change logged to lucas_param_changes.
         Will revert to 30s at session close."
```

##### Multi-Parameter Changes
Lucas supports batch parameter changes in a single prompt:

```
User:   "Set Mila to 15s polling with high severity only, and tell Andres to use half size"
Lucas:  "⚙️ PARAMETER CHANGES (3):
         1. Mila  → poll_interval_sec: 30s → 15s
         2. Mila  → min_severity: medium → high
         3. Andres → default_size_mode: full → half
         Scope: Session (all revert at EoD)

         Type 'confirm' to apply all, or specify numbers to apply selectively."
```

##### Persistence & Revert
- **Session-scoped (default)**: Changes auto-revert when Cathy runs EoD or at hard close
- **Persistent**: Operator adds "persist" to confirmation — change survives restart
- **Manual revert**: `"Revert Mila to defaults"` or `"Undo last parameter change"`
- **Audit trail**: All changes logged with timestamp, previous value, new value, scope, and whether confirmed

##### `lucas_param_changes` Table
| Column          | Type     | Description                              |
|-----------------|----------|------------------------------------------|
| `id`            | INTEGER  | Auto-increment primary key               |
| `timestamp`     | TEXT     | ISO 8601 timestamp                       |
| `agent`         | TEXT     | Target agent name                        |
| `parameter`     | TEXT     | Parameter key                            |
| `old_value`     | TEXT     | Previous value                           |
| `new_value`     | TEXT     | New value applied                        |
| `scope`         | TEXT     | `session` or `persistent`                |
| `reverted`      | BOOLEAN  | Whether this change has been reverted    |
| `reverted_at`   | TEXT     | ISO 8601 timestamp of revert, if any     |

#### Restricted Actions (Code-Only — Lucas Cannot Execute)
These require direct code changes and are **outside Lucas's scope**:
- Modifying daily loss limits or circuit breaker thresholds
- Changing EMA periods, ADX thresholds, or strategy parameters
- Altering contract specifications or rollover config
- Modifying core risk parameters (opening range filter times, news suppression windows beyond the operational range above)
- Changing broker API credentials or webhook URLs
- Contract rollover configuration

---

## Confirmation Protocol

### Standard Confirmation (Single)
```
User:  "Close the MNQ position"
Lucas: "⚠️ CONFIRM: Close 2 MNQ contracts (MNQM6) via Nieves.
        Current P&L on position: -$45.00
        Type 'confirm' to proceed or 'cancel' to abort."
User:  "confirm"
Lucas: "✅ Position closed. Nieves executed MNQ flat. Fill: [details]"
```

### Double Confirmation (Destructive)
```
User:  "Shut everything down"
Lucas: "🔴 CRITICAL: Full session shutdown requested.
        This will close ALL positions across Tradovate and Tradier:
        - MNQ: 2 contracts
        - MYM: 4 contracts  
        - Adrienne options: 1 SPY put spread
        
        Type 'SHUTDOWN' (all caps) to proceed."
User:  "SHUTDOWN"
Lucas: "✅ Full shutdown executed. All positions closed.
        Tradovate: 2 orders filled
        Tradier: 1 order filled
        Nieves event logged. Session suspended."
```

---

## Interface Specifications

### Discord Slash Commands

| Command                        | Description                                    | Maps To              |
|--------------------------------|------------------------------------------------|----------------------|
| `/lucas ask <prompt>`          | Free-form natural language query               | Query layer          |
| `/lucas status`                | Full system health dashboard                   | System health query  |
| `/lucas briefing`              | Retrieve or regenerate today's briefing        | Cynthia query/action |
| `/lucas positions`             | Current positions across all brokers           | Cross-agent query    |
| `/lucas pnl [period]`          | P&L summary (today/week/month)                 | Performance query    |
| `/lucas close <instrument>`    | Close specific position                        | Nieves action        |
| `/lucas shutdown`              | Full session shutdown                          | Nieves action (double confirm) |
| `/lucas config <key> <value>`  | Adjust session configuration                   | Andres config action |
| `/lucas tune <agent> <param> <value>` | Adjust agent operational parameter     | Parameter tuning     |
| `/lucas params <agent>`        | Show current parameters for an agent           | Parameter query      |
| `/lucas revert <agent>`        | Revert agent to default parameters             | Parameter revert     |
| `/lucas diagnose <question>`   | Cross-agent diagnostic analysis                | Cross-agent synthesis|
| `/lucas options <ticker>`      | Trigger options analysis                       | Adrienne action      |
| `/lucas recon`                 | Run EoD reconciliation now                     | Cathy action         |

### Admin UI Integration

Lucas is also accessible via a prompt input field in the SSMB Admin UI:
- Text input with send button (chat-style interface)
- Response rendered as formatted card/panel
- Action confirmations handled inline
- Conversation context maintained within session (multi-turn)
- History of Lucas interactions logged for audit

---

## Architecture

### Request Flow

```
User prompt (Discord or Admin UI)
       │
       ▼
  Lucas Router
  (parse intent via Claude Sonnet)
       │
       ├── READ intent ──────► Data Aggregator
       │                         ├── SQLite queries
       │                         ├── Agent state dicts
       │                         ├── Broker API calls
       │                         └── System health checks
       │                                  │
       │                                  ▼
       │                         Format response
       │                                  │
       │                                  ▼
       │                         Return to user
       │
       └── WRITE intent ─────► Confirmation Gate
                                    │
                              User confirms?
                                /        \
                              No          Yes
                              │            │
                              ▼            ▼
                           Cancel     Execute action
                                          │
                                          ▼
                                   Log + notify
                                          │
                                          ▼
                                   Return result
```

### Implementation: `lucas.py`

```python
# Module structure

class Lucas:
    def __init__(self, db, agents, config):
        """
        db: SQLite connection (shared with other agents)
        agents: dict of agent references {
            'cynthia': cynthia_agent,
            'andres': andres_agent,
            'nieves': nieves_agent,
            'mila': mila_agent,
            'adrienne': adrienne_agent,
            'cathy': cathy_agent
        }
        config: app config dict
        """
        self.db = db
        self.agents = agents
        self.config = config
        self.pending_confirmations = {}  # user_id -> pending action
        self.conversation_history = {}   # user_id -> message history

    async def handle_prompt(self, user_id: str, prompt: str) -> dict:
        """Main entry point for all Lucas interactions."""
        # 1. Check for pending confirmation response
        # 2. Classify intent via Claude Sonnet
        # 3. Route to read or write handler
        # 4. Format and return response
        pass

    async def classify_intent(self, prompt: str, history: list) -> dict:
        """
        Call Claude Sonnet to parse natural language into structured intent.
        Returns: {
            'type': 'read' | 'write',
            'target_agent': str | None,
            'action': str,
            'parameters': dict,
            'requires_confirmation': bool,
            'confirmation_level': 'standard' | 'double'
        }
        """
        pass

    async def execute_read(self, intent: dict) -> dict:
        """Route read queries to appropriate data sources."""
        pass

    async def execute_write(self, intent: dict, user_id: str) -> dict:
        """Stage write action and request confirmation."""
        pass

    async def confirm_action(self, user_id: str, confirmation: str) -> dict:
        """Validate confirmation and execute staged action."""
        pass

    def format_response(self, result: dict, channel: str) -> dict:
        """Format response for Discord embed or Admin UI card."""
        pass
```

### Intent Classification Prompt (Claude Sonnet)

```
You are Lucas, the administrative intelligence agent for the SSMB trading system.
Parse the user's request into a structured intent. You have access to these agents
and their capabilities:

- Cynthia: morning briefings, market bias, regime/tone data
- Andres: session config, size mode, qty overrides, gap-and-go flag
- Nieves: risk enforcement, position closure, circuit breaker status, P&L monitoring
- Mila: news intelligence, suppression state, breaking news
- Adrienne: options analysis, IV rank, Greeks, chain data, options positions
- Cathy: EoD reconciliation, session grades, trade log, orphan detection

System data: WebSocket status, scheduler jobs, error logs, deployment health

Respond with JSON only:
{
  "type": "read" | "write",
  "target_agent": "cynthia" | "andres" | "nieves" | "mila" | "adrienne" | "cathy" | "system" | "cross",
  "action": "<specific_action>",
  "parameters": {},
  "requires_confirmation": true | false,
  "confirmation_level": "standard" | "double"
}
```

### Security: Trade Secret Protection

Lucas must **never** reveal in any response:
- Strategy parameters (EMA periods, ADX thresholds, confirmation timeframes)
- Risk thresholds (daily loss limits, circuit breaker counts, exact suppression windows)
- Signal logic or entry/exit criteria
- Proprietary indicator formulas (Pine Script logic)
- Position sizing algorithms or Kelly criterion inputs
- Edge-specific patterns or regime classification logic

If a query would require exposing protected parameters, Lucas responds with operational status only:
```
✅ "The 5m strategy is currently active and generating signals."
❌ "The 5m strategy uses 5/13 EMA crossover with ADX > 20 confirmation."
```

This applies even to the operator — Lucas defaults to operational language.
The operator can override this per-session with a verbal unlock if needed,
but the default posture is protected.

---

## Data Access Map

| Data Source                | Access Method                      | Agents Using It       |
|----------------------------|------------------------------------|-----------------------|
| `cynthia_briefings` table  | SQLite query                       | Cynthia, Andres       |
| `eod_sessions` table       | SQLite query                       | Cathy, Andres         |
| `nieves_events` table      | SQLite query                       | Nieves                |
| `trade_log` table          | SQLite query                       | Cathy, Nieves         |
| `session_config` dict      | In-memory (Andres module)          | Andres                |
| `news_state` dict          | In-memory (Mila module)            | Mila                  |
| `_adrienne_positions`      | In-memory (Adrienne module)        | Adrienne, Nieves      |
| Tradovate positions        | REST API / WebSocket               | Nieves, Cathy         |
| Tradier positions          | REST API                           | Nieves, Adrienne      |
| Scheduler jobs             | APScheduler runtime                | System                |
| WebSocket status           | Connection state flags             | System                |
| Error log                  | In-memory buffer or log file       | System                |

---

## Discord Embed Formatting

### Query Response
```
┌─────────────────────────────────────┐
│ 🔍 Lucas — Query Result             │
├─────────────────────────────────────┤
│ Asked: "What was today's bias?"     │
│                                     │
│ Cynthia's Morning Briefing (7:30am) │
│ ▸ Bias: BULLISH                     │
│ ▸ Confidence: 72%                   │
│ ▸ Session 1: Favor long setups      │
│ ▸ Risk Alerts: CPI data at 8:30am  │
│                                     │
│ 📎 Source: cynthia_briefings #1247  │
└─────────────────────────────────────┘
```

### Action Confirmation
```
┌─────────────────────────────────────┐
│ ⚠️ Lucas — Action Required          │
├─────────────────────────────────────┤
│ Action: Close MNQ position          │
│ Details:                            │
│ ▸ Instrument: MNQM6                 │
│ ▸ Quantity: 2 contracts             │
│ ▸ Current P&L: -$45.00             │
│ ▸ Executor: Nieves                  │
│                                     │
│ Type 'confirm' to proceed           │
│ Type 'cancel' to abort              │
└─────────────────────────────────────┘
```

### System Status Dashboard
```
┌─────────────────────────────────────┐
│ 📊 Lucas — System Status            │
├─────────────────────────────────────┤
│ Agents:                             │
│ ▸ Cynthia  ✅ Briefing sent 7:30am │
│ ▸ Andres   ✅ Config set 9:15am    │
│ ▸ Nieves   🟢 Active (monitoring)  │
│ ▸ Mila     🟢 Active (no suppress) │
│ ▸ Adrienne ⚪ Idle (no trigger)    │
│ ▸ Cathy    ⏳ Scheduled 3:35pm     │
│                                     │
│ Connections:                        │
│ ▸ Tradovate WS: 🟢 Connected       │
│ ▸ Tradier API:  🟢 OK              │
│                                     │
│ Session P&L: +$127.50              │
│ Fills today: 6                      │
│ Circuit breaker: OFF (0/3 losses)  │
└─────────────────────────────────────┘
```

---

## Logging & Audit

All Lucas interactions are logged to `lucas_interactions` table:

| Column          | Type     | Description                        |
|-----------------|----------|------------------------------------|
| `id`            | INTEGER  | Auto-increment primary key         |
| `timestamp`     | TEXT     | ISO 8601 timestamp                 |
| `user_id`       | TEXT     | Discord user ID or UI session ID   |
| `channel`       | TEXT     | `discord` or `admin_ui`            |
| `prompt`        | TEXT     | Raw user input                     |
| `intent`        | TEXT     | JSON of classified intent          |
| `response`      | TEXT     | Lucas response text                |
| `action_taken`  | TEXT     | Action executed (if write), or NULL|
| `confirmed`     | BOOLEAN  | Whether confirmation was given     |

---

## Error Handling

| Scenario                        | Lucas Behavior                                      |
|---------------------------------|-----------------------------------------------------|
| Agent unreachable               | Report which agent is down, suggest restart          |
| DB query fails                  | Return error with table/query context, no raw SQL    |
| Broker API timeout              | Report timeout, offer retry                          |
| Ambiguous intent                | Ask clarifying question (max 1 follow-up)            |
| Unauthorized action             | Explain why the action is restricted (code-only)     |
| Confirmation timeout (5 min)    | Cancel pending action, notify user                   |

---

## Build Dependencies

Lucas depends on the following being operational:
- `db.py` — SQLite access layer (shared)
- All six agent modules importable with state-query methods
- Claude API access (Sonnet for intent classification + response generation)
- Discord bot framework (slash command registration)
- Admin UI WebSocket or API endpoint for UI-based prompts

### Suggested Build Order
1. `lucas.py` — core class with intent classification and read routing
2. Add query methods to each existing agent (expose state for Lucas)
3. Discord slash command registration (`/lucas`)
4. Write action handlers with confirmation protocol
5. Admin UI integration (prompt input + response rendering)
6. `lucas_interactions` table migration
7. Cross-agent diagnostic queries
8. System health monitoring integration

---

## Future Enhancements

- **Scheduled reports**: "Lucas, send me a P&L summary every Friday at 4pm"
- **Alert routing**: "Lucas, ping me if Nieves triggers circuit breaker"
- **Playbook execution**: "Lucas, run the pre-FOMC playbook" (predefined multi-step sequences)
- **Voice interface**: Integrate with Discord voice for hands-free queries during trading hours
- **Multi-user access control**: Role-based permissions if other operators are added
