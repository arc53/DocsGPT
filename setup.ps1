# DocsGPT Setup PowerShell Script for Windows
# PowerShell -ExecutionPolicy Bypass -File .\setup.ps1

# Script execution policy - uncomment if needed
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

# Set error action preference
$ErrorActionPreference = "Stop"

# Get current script directory
$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Definition
$COMPOSE_FILE_HUB = Join-Path -Path $SCRIPT_DIR -ChildPath "deployment\docker-compose-hub.yaml"
$COMPOSE_FILE_LOCAL = Join-Path -Path $SCRIPT_DIR -ChildPath "deployment\docker-compose.yaml"
$COMPOSE_FILE = $COMPOSE_FILE_HUB
$ENV_FILE = Join-Path -Path $SCRIPT_DIR -ChildPath ".env"

# Function to write colored text
function Write-ColorText {
    param (
        [Parameter(Mandatory=$true)][string]$Text,
        [Parameter()][string]$ForegroundColor = "White",
        [Parameter()][switch]$Bold
    )

    $params = @{
        ForegroundColor = $ForegroundColor
        NoNewline = $false
    }

    if ($Bold) {
        # PowerShell doesn't have bold
        Write-Host $Text @params
    } else {
        Write-Host $Text @params
    }
}

# Animation function (Windows PowerShell version of animate_dino)
function Animate-Dino {
    [Console]::CursorVisible = $false

    # Clear screen
    Clear-Host

    # Static DocsGPT text
    $static_text = @(
        "  ____                  ____ ____ _____ "
        " |  _ \  ___   ___ ___ / ___|  _ \_   _|"
        " | | | |/ _ \ / __/ __| |  _| |_) || |  "
        " | |_| | (_) | (__\__ \ |_| |  __/ | |  "
        " |____/ \___/ \___|___/\____|_|    |_|  "
        "                                        "
    )

    # Print static text
    foreach ($line in $static_text) {
        Write-Host $line
    }

    # Dino ASCII art
    $dino_lines = @(
        "                                     #########      "
        "                                   #############    "
        "                                  ##################"
        "                                ####################"
        "                              ######################"
        "                    #######################   ######"
        "                 ###############################    "
        "              ##################################    "
        "            ################ ############           "
        "           ################## ##########            "
        "         ##################### ########             "
        "        ###################### ###### ###           "
        "      ############  ##########    #### ##           "
        "     #############  #########       #####           "
        "   ##############  #########                        "
        " ############## ##########                          "
        "############    #######                             "
        " ######         ######   ####                       "
        "                ################                    "
        "                #################                   "
    )

    # Save cursor position
    $cursorPos = $Host.UI.RawUI.CursorPosition

    # Build-up animation
    for ($i = 0; $i -lt $dino_lines.Count; $i++) {
        # Restore cursor position
        $Host.UI.RawUI.CursorPosition = $cursorPos
        
        # Display lines up to current index
        for ($j = 0; $j -le $i; $j++) {
            Write-Host $dino_lines[$j]
        }
        
        # Slow down animation
        Start-Sleep -Milliseconds 50
    }

    # Pause at end of animation
    Start-Sleep -Milliseconds 500

    # Clear the animation
    $Host.UI.RawUI.CursorPosition = $cursorPos
    
    # Clear from cursor to end of screen
    for ($i = 0; $i -lt $dino_lines.Count; $i++) {
        Write-Host (" " * $dino_lines[0].Length)
    }
    
    # Restore cursor position for next output
    $Host.UI.RawUI.CursorPosition = $cursorPos
    
    # Show cursor again
    [Console]::CursorVisible = $true
}

# Check and start Docker function
function Check-AndStartDocker {
    # Check if Docker is running
    try {
        $dockerRunning = $false
        
        # First try with 'docker info' which should work if Docker is fully operational
        try {
            $dockerInfo = docker info 2>&1
            # If we get here without an exception, Docker is running
            Write-ColorText "Docker is already running." -ForegroundColor "Green"
            return $true
        } catch {
            # Docker info command failed
        }
        
        # Check if Docker process is running
        $dockerProcess = Get-Process "Docker Desktop" -ErrorAction SilentlyContinue
        if ($dockerProcess) {
            # Docker Desktop is running, but might not be fully initialized
            Write-ColorText "Docker Desktop is starting up. Waiting for it to be ready..." -ForegroundColor "Yellow"
            
            # Wait for Docker to become operational
            $attempts = 0
            $maxAttempts = 30
            
            while ($attempts -lt $maxAttempts) {
                try {
                    $null = docker ps 2>&1
                    Write-ColorText "Docker is now operational." -ForegroundColor "Green"
                    return $true
                } catch {
                    Write-Host "." -NoNewline
                    Start-Sleep -Seconds 2
                    $attempts++
                }
            }
            
            Write-ColorText "`nDocker Desktop is running but not responding to commands. Please check Docker status." -ForegroundColor "Red"
            return $false
        }
        
        # Docker is not running, attempt to start it
        Write-ColorText "Docker is not running. Attempting to start Docker Desktop..." -ForegroundColor "Yellow"
        
        # Docker Desktop locations to check
        $dockerPaths = @(
            "${env:ProgramFiles}\Docker\Docker\Docker Desktop.exe",
            "${env:ProgramFiles(x86)}\Docker\Docker\Docker Desktop.exe",
            "$env:LOCALAPPDATA\Docker\Docker\Docker Desktop.exe"
        )
        
        $dockerPath = $null
        foreach ($path in $dockerPaths) {
            if (Test-Path $path) {
                $dockerPath = $path
                break
            }
        }
        
        if ($null -eq $dockerPath) {
            Write-ColorText "Docker Desktop not found. Please install Docker Desktop or start it manually." -ForegroundColor "Red"
            return $false
        }
        
        # Start Docker Desktop
        try {
            Start-Process $dockerPath
            Write-Host -NoNewline "Waiting for Docker to start"
            
            # Wait for Docker to be ready
            $attempts = 0
            $maxAttempts = 60  # 60 x 2 seconds = maximum 2 minutes wait
            
            while ($attempts -lt $maxAttempts) {
                try {
                    $null = docker ps 2>&1
                    Write-Host "`nDocker has started successfully!"
                    return $true
                } catch {
                    # Show waiting animation
                    Write-Host -NoNewline "."
                    Start-Sleep -Seconds 2
                    $attempts++
                    
                    if ($attempts % 3 -eq 0) {
                        Write-Host "`r" -NoNewline
                        Write-Host "Waiting for Docker to start   " -NoNewline
                    }
                }
            }
            
            Write-ColorText "`nDocker did not start within the expected time. Please start Docker Desktop manually." -ForegroundColor "Red"
            return $false
        } catch {
            Write-ColorText "Failed to start Docker Desktop. Please start it manually." -ForegroundColor "Red"
            return $false
        }
    } catch {
        Write-ColorText "Error checking Docker status: $_" -ForegroundColor "Red"
        return $false
    }
}

# Function to prompt the user for the main menu choice
function Prompt-MainMenu {
    Write-Host ""
    Write-ColorText "Welcome to DocsGPT Setup!" -ForegroundColor "White" -Bold
    Write-ColorText "How would you like to proceed?" -ForegroundColor "White"
    Write-ColorText "1) Use DocsGPT Public API Endpoint (simple and free, uses pre-built Docker images from Docker Hub for fastest setup)" -ForegroundColor "Yellow"
    Write-ColorText "2) Serve Local (with Ollama)" -ForegroundColor "Yellow"
    Write-ColorText "3) Connect Local Inference Engine" -ForegroundColor "Yellow"
    Write-ColorText "4) Connect Cloud API Provider" -ForegroundColor "Yellow"
    Write-ColorText "5) Advanced: Build images locally (for developers)" -ForegroundColor "Yellow"
    Write-Host ""
    Write-ColorText "By default, DocsGPT uses pre-built images from Docker Hub for a fast, reliable, and consistent experience. This avoids local build errors and speeds up onboarding. Advanced users can choose to build images locally if needed." -ForegroundColor "White"
    Write-Host ""
    $script:main_choice = Read-Host "Choose option (1-5)"
}

# Function to prompt for Local Inference Engine options
function Prompt-LocalInferenceEngineOptions {
    Clear-Host
    Write-Host ""
    Write-ColorText "Connect Local Inference Engine" -ForegroundColor "White" -Bold
    Write-ColorText "Choose your local inference engine:" -ForegroundColor "White"
    Write-ColorText "1) LLaMa.cpp" -ForegroundColor "Yellow"
    Write-ColorText "2) Ollama" -ForegroundColor "Yellow"
    Write-ColorText "3) Text Generation Inference (TGI)" -ForegroundColor "Yellow"
    Write-ColorText "4) SGLang" -ForegroundColor "Yellow"
    Write-ColorText "5) vLLM" -ForegroundColor "Yellow"
    Write-ColorText "6) Aphrodite" -ForegroundColor "Yellow"
    Write-ColorText "7) FriendliAI" -ForegroundColor "Yellow"
    Write-ColorText "8) LMDeploy" -ForegroundColor "Yellow"
    Write-ColorText "b) Back to Main Menu" -ForegroundColor "Yellow"
    Write-Host ""
    $script:engine_choice = Read-Host "Choose option (1-8, or b)"
}

# Function to prompt for Cloud API Provider options
function Prompt-CloudAPIProviderOptions {
    Clear-Host
    Write-Host ""
    Write-ColorText "Connect Cloud API Provider" -ForegroundColor "White" -Bold
    Write-ColorText "Choose your Cloud API Provider:" -ForegroundColor "White"
    Write-ColorText "1) OpenAI" -ForegroundColor "Yellow"
    Write-ColorText "2) Google Gemini (AI Studio API key)" -ForegroundColor "Yellow"
    Write-ColorText "3) Anthropic (Claude)" -ForegroundColor "Yellow"
    Write-ColorText "4) Groq" -ForegroundColor "Yellow"
    Write-ColorText "5) Novita" -ForegroundColor "Yellow"
    Write-ColorText "b) Back to Main Menu" -ForegroundColor "Yellow"
    Write-Host ""
    $script:provider_choice = Read-Host "Choose option (1-5, or b)"
}

# Function to prompt for Ollama CPU/GPU options
function Prompt-OllamaOptions {
    Clear-Host
    Write-Host ""
    Write-ColorText "Serve Local with Ollama" -ForegroundColor "White" -Bold
    Write-ColorText "Choose how to serve Ollama:" -ForegroundColor "White"
    Write-ColorText "1) CPU" -ForegroundColor "Yellow"
    Write-ColorText "2) GPU" -ForegroundColor "Yellow"
    Write-ColorText "b) Back to Main Menu" -ForegroundColor "Yellow"
    Write-Host ""
    $script:ollama_choice = Read-Host "Choose option (1-2, or b)"
}

# ========================
# .env helpers
# ========================

# .env holds API keys and the JWT, encryption and OIDC secrets, so only the current user may read it
function Protect-EnvFile {
    try {
        if ($PSVersionTable.PSEdition -eq "Desktop" -or $IsWindows) {
            # Drop the entries inherited from the folder (Users, Authenticated Users) and grant the current user alone.
            $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
            & icacls "$ENV_FILE" /inheritance:r /grant:r "*${sid}:(F)" | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "icacls exited with $LASTEXITCODE" }
        } else {
            & chmod 600 "$ENV_FILE"
        }
    } catch {
        Write-ColorText "Could not limit $ENV_FILE to your user ($_). It holds secrets: restrict its permissions yourself." -ForegroundColor "Yellow"
    }
}

# Start a new, empty .env and lock it down before any secret is written to it
function Reset-EnvFile {
    [System.IO.File]::WriteAllText($ENV_FILE, "")
    Protect-EnvFile
}

# The value as written in .env, so Docker Compose (env_file and --env-file) and python-dotenv (a native
# run) both read it back unchanged. Only Compose does for a value holding a $ together with a single
# quote, ${, or a backslash pair python-dotenv decodes; Write-EnvValue warns about those.
function Format-EnvValue {
    param([string]$Value)
    if ($Value -cmatch '^[A-Za-z0-9_./:@+,=-]*$') { return $Value }
    if (-not ($Value.Contains("'") -or $Value.Contains('${') -or $Value.Contains('\\') -or $Value.EndsWith('\'))) {
        # Single quotes are literal to Compose; python-dotenv only expands ${...} and decodes \\ and \' in them.
        return "'$Value'"
    }
    # Double quotes: both decode \\ and \". Compose also interpolates $, which $$ keeps literal, while
    # python-dotenv keeps $$ as it is; a value without a $ reads the same to both.
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"').Replace('$', '$$') + '"'
}

# The value of a .env assignment, without the quotes Format-EnvValue adds
function ConvertFrom-EnvValue {
    param([string]$Raw)
    if ($Raw.Length -ge 2 -and $Raw.StartsWith("'") -and $Raw.EndsWith("'")) { return $Raw.Substring(1, $Raw.Length - 2) }
    if ($Raw.Length -ge 2 -and $Raw.StartsWith('"') -and $Raw.EndsWith('"')) {
        $evaluator = { param($m) if ($m.Groups[1].Success) { $m.Groups[1].Value } else { '$' } }
        return [regex]::Replace($Raw.Substring(1, $Raw.Length - 2), '\\([\\"])|\$\$', $evaluator)
    }
    return $Raw
}

# Append KEY=RAW to .env as it stands: RAW is a value read from a .env, already quoted
function Write-EnvRaw {
    param([string]$Key, [string]$Raw)
    if (-not (Test-Path $ENV_FILE)) { Reset-EnvFile }
    "$Key=$Raw" | Add-Content -Path $ENV_FILE -Encoding utf8
}

# Append KEY=VALUE to .env, quoted as Format-EnvValue does
function Write-EnvValue {
    param([string]$Key, [string]$Value)
    $formatted = Format-EnvValue $Value
    if ($formatted.StartsWith('"') -and $Value.Contains('$')) {
        Write-ColorText "$Key is written for Docker Compose; a native (non-Docker) run reads it differently. Edit it in .env if you run DocsGPT natively." -ForegroundColor "Yellow"
    }
    Write-EnvRaw $Key $formatted
}

# ========================
# Advanced Settings Functions
# ========================

# Vector Store configuration
function Configure-VectorStore {
    Write-Host ""
    Write-ColorText "Vector Store Configuration" -ForegroundColor "White" -Bold
    Write-ColorText "Choose your vector store:" -ForegroundColor "White"
    Write-ColorText "1) pgvector (default: in the bundled Postgres, every feature)" -ForegroundColor "Yellow"
    Write-ColorText "2) FAISS (local files; no hybrid search or GraphRAG)" -ForegroundColor "Yellow"
    Write-ColorText "3) Qdrant (no hybrid search or GraphRAG)" -ForegroundColor "Yellow"
    Write-ColorText "Community-supported (basic features, an optional dependency):" -ForegroundColor "White"
    Write-ColorText "4) Milvus" -ForegroundColor "Yellow"
    Write-ColorText "5) Elasticsearch" -ForegroundColor "Yellow"
    Write-ColorText "6) MongoDB (Atlas Vector Search)" -ForegroundColor "Yellow"
    Write-ColorText "7) OceanBase (MySQL mode)" -ForegroundColor "Yellow"
    Write-ColorText "b) Back" -ForegroundColor "Yellow"
    Write-Host ""
    $vs_choice = Read-Host "Choose option (1-7, or b)"

    if (@("1", "2", "3", "4", "5", "6") -contains $vs_choice) { Remove-EnvKeys @("VECTOR_STORE") }
    switch ($vs_choice) {
        "1" {
            Write-EnvValue VECTOR_STORE "pgvector"
            $pgvector_conn = Read-Host "Enter a pgvector connection string (leave empty to use the bundled Postgres)"
            Remove-EnvKeys @("PGVECTOR_CONNECTION_STRING")
            if ($pgvector_conn) { Write-EnvValue PGVECTOR_CONNECTION_STRING "$pgvector_conn" }
            Write-ColorText "Vector store set to pgvector." -ForegroundColor "Green"
        }
        "2" {
            Write-EnvValue VECTOR_STORE "faiss"
            Write-ColorText "Vector store set to FAISS." -ForegroundColor "Green"
        }
        "3" {
            Write-EnvValue VECTOR_STORE "qdrant"
            Remove-EnvKeys @("QDRANT_URL", "QDRANT_API_KEY", "QDRANT_COLLECTION_NAME")
            $qdrant_url = Read-Host "Enter Qdrant URL (e.g. http://localhost:6333)"
            if ($qdrant_url) { Write-EnvValue QDRANT_URL "$qdrant_url" }
            $qdrant_key = Read-Host "Enter Qdrant API key (leave empty if none)"
            if ($qdrant_key) { Write-EnvValue QDRANT_API_KEY "$qdrant_key" }
            $qdrant_collection = Read-Host "Enter Qdrant collection name (default: docsgpt)"
            if ([string]::IsNullOrEmpty($qdrant_collection)) { $qdrant_collection = "docsgpt" }
            Write-EnvValue QDRANT_COLLECTION_NAME "$qdrant_collection"
            Write-ColorText "Vector store set to Qdrant." -ForegroundColor "Green"
        }
        "4" {
            Write-EnvValue VECTOR_STORE "milvus"
            Remove-EnvKeys @("MILVUS_URI", "MILVUS_TOKEN", "MILVUS_COLLECTION_NAME")
            $milvus_uri = Read-Host "Enter Milvus URI (default: ./milvus_local.db)"
            if ([string]::IsNullOrEmpty($milvus_uri)) { $milvus_uri = "./milvus_local.db" }
            Write-EnvValue MILVUS_URI "$milvus_uri"
            $milvus_token = Read-Host "Enter Milvus token (leave empty if none)"
            if ($milvus_token) { Write-EnvValue MILVUS_TOKEN "$milvus_token" }
            $milvus_collection = Read-Host "Enter Milvus collection name (default: docsgpt)"
            if ([string]::IsNullOrEmpty($milvus_collection)) { $milvus_collection = "docsgpt" }
            Write-EnvValue MILVUS_COLLECTION_NAME "$milvus_collection"
            Use-StoreExtra "milvus"
            Write-ColorText "Vector store set to Milvus." -ForegroundColor "Green"
        }
        "5" {
            Write-EnvValue VECTOR_STORE "elasticsearch"
            Remove-EnvKeys @("ELASTIC_URL", "ELASTIC_CLOUD_ID", "ELASTIC_USERNAME", "ELASTIC_PASSWORD", "ELASTIC_INDEX")
            $elastic_url = Read-Host "Enter Elasticsearch URL (e.g. http://localhost:9200)"
            if ($elastic_url) { Write-EnvValue ELASTIC_URL "$elastic_url" }
            $elastic_cloud_id = Read-Host "Enter Elasticsearch Cloud ID (leave empty if using URL)"
            if ($elastic_cloud_id) { Write-EnvValue ELASTIC_CLOUD_ID "$elastic_cloud_id" }
            $elastic_user = Read-Host "Enter Elasticsearch username (leave empty if none)"
            if ($elastic_user) { Write-EnvValue ELASTIC_USERNAME "$elastic_user" }
            $elastic_pass = Read-Host "Enter Elasticsearch password (leave empty if none)"
            if ($elastic_pass) { Write-EnvValue ELASTIC_PASSWORD "$elastic_pass" }
            $elastic_index = Read-Host "Enter Elasticsearch index name (default: docsgpt)"
            if ([string]::IsNullOrEmpty($elastic_index)) { $elastic_index = "docsgpt" }
            Write-EnvValue ELASTIC_INDEX "$elastic_index"
            Use-StoreExtra "elasticsearch"
            Write-ColorText "Vector store set to Elasticsearch." -ForegroundColor "Green"
        }
        "6" {
            Write-EnvValue VECTOR_STORE "mongodb"
            Remove-EnvKeys @("MONGO_URI")
            $mongo_uri = Read-Host "Enter MongoDB Atlas connection string (mongodb+srv://...)"
            if ($mongo_uri) { Write-EnvValue MONGO_URI "$mongo_uri" }
            Use-StoreExtra "mongodb"
            Write-ColorText "Vector store set to MongoDB." -ForegroundColor "Green"
        }
        "7" {
            $uriPrompt = "Enter OceanBase URI (mysql://user:password@host:port/database)"
            $savedUri = ConvertFrom-EnvValue (Get-PreviousEnvValue "OCEANBASE_URI")
            if ([string]::IsNullOrWhiteSpace($savedUri)) {
                $obUri = Read-Required $uriPrompt
            } else {
                $obUri = Read-Host "$uriPrompt [Enter to keep existing]"
                if ($null -eq $obUri) { exit 1 }
            }
            if (-not [string]::IsNullOrWhiteSpace($obUri)) {
                Remove-EnvKeys @("OCEANBASE_URI")
                Write-EnvValue OCEANBASE_URI $obUri.Trim()
            }
            Remove-EnvKeys @("VECTOR_STORE")
            Write-EnvValue VECTOR_STORE "oceanbase"
            $currentTable = ConvertFrom-EnvValue (Get-PreviousEnvValue "OCEANBASE_TABLE_NAME")
            if (-not $currentTable) { $currentTable = "docsgpt_oceanbase_chunks" }
            $obTable = Read-Host "OceanBase table name [$currentTable]"
            if (-not $obTable) { $obTable = $currentTable }
            Remove-EnvKeys @("OCEANBASE_TABLE_NAME")
            Write-EnvValue OCEANBASE_TABLE_NAME $obTable
            Use-StoreExtra "oceanbase"
        }
        {$_ -eq "b" -or $_ -eq "B"} { return }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
}

# A community-supported store's client is an optional extra. Locally built images get it through
# the EXTRAS build arg; the pre-built images leave it out.
function Use-StoreExtra {
    param([string]$Extra)
    if ($COMPOSE_FILE -eq $COMPOSE_FILE_LOCAL) {
        $extras = ConvertFrom-EnvValue (Get-PreviousEnvValue "EXTRAS")
        if ((",$extras,") -notlike "*,$Extra,*") {
            Remove-EnvKeys @("EXTRAS")
            $extras = if ([string]::IsNullOrEmpty($extras)) { $Extra } else { "$extras,$Extra" }
            Write-EnvValue EXTRAS $extras
        }
        Write-ColorText "The $Extra extra will be built into the images (EXTRAS=$extras)." -ForegroundColor "Green"
    } else {
        Write-ColorText "The pre-built images leave out the $Extra client, so this store will not work with them." -ForegroundColor "Yellow"
        Write-ColorText "Build the images locally instead (option 5 of the main menu, then choose this store again)." -ForegroundColor "Yellow"
    }
}

# The store's settings a rerun carries over from the .env it overwrites, as they were written there:
# without its address and credentials the store would look empty, and without EXTRAS a locally
# built image would lack its client. Only keys that .env held come back; the last one of a key wins.
function Keep-StoreSettings {
    foreach ($line in $script:PREVIOUS_STORE_SETTINGS) {
        $key = $line.Substring(0, $line.IndexOf("="))
        $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
        if ($content -cmatch "(?m)^$key=") { continue }
        $last = $script:PREVIOUS_STORE_SETTINGS | Where-Object { $_.StartsWith("$key=") } | Select-Object -Last 1
        Write-EnvRaw $key $last.Substring($key.Length + 1)
    }
}

# The vector store. A rerun keeps the one in the .env it overwrites, since the sources are in it,
# and an earlier .env without VECTOR_STORE keeps FAISS, the default when unset. A new install gets
# pgvector, which the bundled Postgres image carries.
function Ensure-VectorStore {
    Keep-StoreSettings
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    if ($content -match "(?m)^VECTOR_STORE=") { return }
    if (-not [string]::IsNullOrEmpty($script:PREVIOUS_VECTOR_STORE)) {
        Write-EnvRaw VECTOR_STORE $script:PREVIOUS_VECTOR_STORE
    } elseif (-not $script:HAD_ENV_FILE) {
        Write-EnvValue VECTOR_STORE "pgvector"
    }
}

# Embeddings configuration
function Configure-Embeddings {
    Write-Host ""
    Write-ColorText "Embeddings Configuration" -ForegroundColor "White" -Bold
    Write-ColorText "Changing the model of an install that already has sources: run python -m docsgpt.scripts.reembed to re-embed them with it (a reingest re-embeds one source). Until then, searches on them degrade and their chunks can't be edited." -ForegroundColor "Yellow"
    Write-ColorText "Choose your embeddings provider:" -ForegroundColor "White"
    Write-ColorText "1) Granite multilingual (default, local)" -ForegroundColor "Yellow"
    Write-ColorText "2) OpenAI Embeddings" -ForegroundColor "Yellow"
    Write-ColorText "3) Custom Remote Embeddings (OpenAI-compatible API)" -ForegroundColor "Yellow"
    Write-ColorText "4) all-mpnet-base-v2 (legacy local, English-only)" -ForegroundColor "Yellow"
    Write-ColorText "b) Back" -ForegroundColor "Yellow"
    Write-Host ""
    $emb_choice = Read-Host "Choose option (1-4, or b)"

    switch ($emb_choice) {
        "1" {
            Write-EnvValue EMBEDDINGS_NAME "ibm-granite/granite-embedding-311m-multilingual-r2"
            Write-ColorText "Embeddings set to granite-311m-multilingual-r2 (local)." -ForegroundColor "Green"
        }
        "2" {
            Write-EnvValue EMBEDDINGS_NAME "openai_text-embedding-ada-002"
            $emb_key = Read-Host "Enter OpenAI API key for embeddings (leave empty to reuse API_KEY, only if the LLM provider is OpenAI)"
            if ($emb_key) { Write-EnvValue EMBEDDINGS_KEY "$emb_key" }
            Write-ColorText "Embeddings set to OpenAI." -ForegroundColor "Green"
        }
        "3" {
            $emb_name = Read-Host "Enter embeddings model name"
            if ($emb_name) { Write-EnvValue EMBEDDINGS_NAME "$emb_name" }
            $emb_url = Read-Host "Enter remote embeddings API base URL"
            if ($emb_url) { Write-EnvValue EMBEDDINGS_BASE_URL "$emb_url" }
            $emb_key = Read-Host "Enter embeddings API key (leave empty if none)"
            if ($emb_key) { Write-EnvValue EMBEDDINGS_KEY "$emb_key" }
            Write-ColorText "Custom remote embeddings configured." -ForegroundColor "Green"
        }
        "4" {
            Write-EnvValue EMBEDDINGS_NAME "huggingface_sentence-transformers/all-mpnet-base-v2"
            Write-ColorText "Embeddings set to all-mpnet-base-v2 (legacy local)." -ForegroundColor "Green"
        }
        {$_ -eq "b" -or $_ -eq "B"} { return }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
}

# Authentication configuration
function Configure-Auth {
    Write-Host ""
    Write-ColorText "Authentication Configuration" -ForegroundColor "White" -Bold
    Write-ColorText "Choose authentication type:" -ForegroundColor "White"
    Write-ColorText "1) None (default): no sign-in, every visitor shares one account" -ForegroundColor "Yellow"
    Write-ColorText "2) Simple JWT: one shared access token, everyone who has it is the same user" -ForegroundColor "Yellow"
    Write-ColorText "3) Session JWT: keeps browsers apart, but anyone who can reach DocsGPT gets in" -ForegroundColor "Yellow"
    Write-ColorText "4) OIDC: separate accounts, sign-in through your identity provider (Authentik, Keycloak, Okta, ...)" -ForegroundColor "Yellow"
    Write-ColorText "b) Back" -ForegroundColor "Yellow"
    Write-Host ""
    $auth_choice = Read-Host "Choose option (1-4, or b)"

    switch ($auth_choice) {
        "1" {
            Remove-EnvKeys (@("AUTH_TYPE") + $script:OIDC_ENV_KEYS)
            Write-ColorText "Authentication disabled (default)." -ForegroundColor "Green"
        }
        "2" {
            Remove-EnvKeys (@("AUTH_TYPE") + $script:OIDC_ENV_KEYS)
            Write-EnvValue AUTH_TYPE "simple_jwt"
            Write-JwtSecretKey
            Write-ColorText "Authentication set to Simple JWT." -ForegroundColor "Green"
            Write-ColorText "The page asks for the access token. The backend prints it when it starts:" -ForegroundColor "White"
            Write-ColorText "  docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" logs backend | Select-String `"Simple JWT`"" -ForegroundColor "White"
        }
        "3" {
            Remove-EnvKeys (@("AUTH_TYPE") + $script:OIDC_ENV_KEYS)
            Write-EnvValue AUTH_TYPE "session_jwt"
            Write-JwtSecretKey
            Write-ColorText "Authentication set to Session JWT." -ForegroundColor "Green"
        }
        "4" { Configure-Oidc }
        {$_ -eq "b" -or $_ -eq "B"} { return }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
}

# The OIDC settings Configure-Oidc writes; choosing another mode removes them
$script:OIDC_ENV_KEYS = @("OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_FRONTEND_URL", "OIDC_ADMIN_GROUPS")

# Ask until the answer is not empty; stop the setup when input ends first
function Read-Required {
    param([string]$Prompt)
    $answer = ""
    while ([string]::IsNullOrWhiteSpace($answer)) {
        # Read-Host returns $null when input ends, and throws in a non-interactive session.
        try { $answer = Read-Host $Prompt } catch { $answer = $null }
        if ($null -eq $answer) {
            Write-ColorText "No answer for `"$Prompt`": input ended. Setup stopped." -ForegroundColor "Red"
            exit 1
        }
    }
    return $answer.Trim()
}

# AUTH_TYPE=oidc: sign-in through an OpenID Connect identity provider
function Configure-Oidc {
    Write-Host ""
    Write-ColorText "Register DocsGPT as an OAuth2/OpenID client (authorization code flow) at your identity provider" -ForegroundColor "White"
    Write-ColorText "first. Guide: https://docs.docsgpt.cloud/Deploying/OIDC-SSO" -ForegroundColor "White"
    $issuer = Read-Required "Issuer URL (e.g. https://auth.example.com/application/o/docsgpt/)"
    $client_id = Read-Required "Client ID"
    $client_secret = Read-Host "Client secret (leave empty for a public client; PKCE is always used)"
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    $api_url = ConvertFrom-EnvValue (Get-PreviousEnvValue "API_URL")
    if (-not [string]::IsNullOrEmpty($api_url)) {
        $frontend_url = Read-Host "Address people open DocsGPT at (leave empty for $api_url)"
        if ([string]::IsNullOrWhiteSpace($frontend_url)) { $frontend_url = $api_url }
    } elseif ($content -match "(?m)^DOCSGPT_BIND=0\.0\.0\.0") {
        $frontend_url = Read-Required "Address people open DocsGPT at (e.g. https://docs.example.com or http://192.168.1.10:7091)"
    } else {
        $frontend_url = Read-Host "Address people open DocsGPT at (leave empty for http://localhost:5173)"
        if ([string]::IsNullOrWhiteSpace($frontend_url)) { $frontend_url = "http://localhost:5173" }
    }
    $frontend_url = $frontend_url.Trim().TrimEnd("/")
    $admin_groups = Read-Host "IdP groups whose members become DocsGPT admins, comma-separated (leave empty for none)"

    Remove-EnvKeys (@("AUTH_TYPE") + $script:OIDC_ENV_KEYS)
    Write-EnvValue AUTH_TYPE "oidc"
    Write-EnvValue OIDC_ISSUER $issuer
    Write-EnvValue OIDC_CLIENT_ID $client_id
    if (-not [string]::IsNullOrWhiteSpace($client_secret)) { Write-EnvValue OIDC_CLIENT_SECRET $client_secret }
    Write-EnvValue OIDC_FRONTEND_URL $frontend_url
    if (-not [string]::IsNullOrWhiteSpace($admin_groups)) { Write-EnvValue OIDC_ADMIN_GROUPS $admin_groups }
    Ensure-JwtSecretKey

    # The UI on 5173 calls the API on 7091; the backend image serves the UI on its own port.
    $api_origin = if ($frontend_url -eq "http://localhost:5173") { "http://localhost:7091" } else { $frontend_url }
    Write-ColorText "Authentication set to OIDC." -ForegroundColor "Green"
    Write-ColorText "Register this redirect URI at your identity provider:" -ForegroundColor "White"
    Write-ColorText "  $api_origin/api/auth/oidc/callback" -ForegroundColor "White"
    Write-ColorText "Behind a reverse proxy, set OIDC_REDIRECT_URI in .env to the public callback URL instead." -ForegroundColor "White"
    if ([string]::IsNullOrWhiteSpace($admin_groups)) {
        Write-ColorText "No admin groups set: nobody is an admin until you grant the first one. See" -ForegroundColor "Yellow"
        Write-ColorText "https://docs.docsgpt.cloud/Deploying/Access-Control#bootstrapping-the-first-admin" -ForegroundColor "Yellow"
    }
}

# 32 random bytes as hex, for the generated secrets
function New-HexSecret {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $rng.Dispose()
    return ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
}

# Ask for a JWT signing key; empty keeps the one already in .env (generated, or carried over)
function Write-JwtSecretKey {
    $jwt_key = Read-Host "Enter JWT secret key (leave empty to keep the one in .env)"
    if (-not [string]::IsNullOrEmpty($jwt_key)) {
        Remove-EnvKeys @("JWT_SECRET_KEY")
        Write-EnvValue JWT_SECRET_KEY "$jwt_key"
    }
    Ensure-JwtSecretKey
}

# Drop settings from .env so choosing again does not leave the earlier value behind
function Remove-EnvKeys {
    param([string[]]$Keys)
    if (-not (Test-Path $ENV_FILE)) { return }
    $kept = Get-Content $ENV_FILE | Where-Object {
        $line = $_
        -not ($Keys | Where-Object { $line.StartsWith("$_=") })
    }
    Set-Content -Path $ENV_FILE -Value $kept -Encoding utf8
}

# Integrations configuration
function Configure-Integrations {
    Write-Host ""
    Write-ColorText "Integrations Configuration" -ForegroundColor "White" -Bold
    Write-ColorText "1) Google Drive" -ForegroundColor "Yellow"
    Write-ColorText "2) GitHub" -ForegroundColor "Yellow"
    Write-ColorText "b) Back" -ForegroundColor "Yellow"
    Write-Host ""
    $int_choice = Read-Host "Choose option (1-2, or b)"

    switch ($int_choice) {
        "1" {
            $google_id = Read-Host "Enter Google OAuth Client ID"
            if ($google_id) { Write-EnvValue GOOGLE_CLIENT_ID "$google_id" }
            $google_secret = Read-Host "Enter Google OAuth Client Secret"
            if ($google_secret) { Write-EnvValue GOOGLE_CLIENT_SECRET "$google_secret" }
            Write-ColorText "Google Drive integration configured." -ForegroundColor "Green"
        }
        "2" {
            $github_token = Read-Host "Enter GitHub Personal Access Token (with repo read access)"
            if ($github_token) { Write-EnvValue GITHUB_ACCESS_TOKEN "$github_token" }
            Write-ColorText "GitHub integration configured." -ForegroundColor "Green"
        }
        {$_ -eq "b" -or $_ -eq "B"} { return }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
}

# Document Processing configuration
function Configure-DocProcessing {
    Write-Host ""
    Write-ColorText "Document Processing Configuration" -ForegroundColor "White" -Bold
    $pdf_image = Read-Host "Parse PDF pages as images for better table/chart extraction? (y/N)"
    if ($pdf_image -eq "y" -or $pdf_image -eq "Y") {
        Write-EnvValue PARSE_PDF_AS_IMAGE "true"
        Write-ColorText "PDF-as-image parsing enabled." -ForegroundColor "Green"
    }

    # OCR needs the tesseract binary. The default (slim) images ship without
    # it; the pre-built "-docling" image variant bakes tesseract, the docling
    # layout engine and its models in, so with Docker Hub images OCR means
    # switching the variant. Locally built images get it via build args.
    $ocr_enabled = Read-Host "Enable OCR for scanned PDFs and images? (y/N)"
    if (-not ($ocr_enabled -eq "y" -or $ocr_enabled -eq "Y")) {
        return
    }
    Write-EnvValue OCR_ENABLED "true"
    if ($COMPOSE_FILE -ne $COMPOSE_FILE_LOCAL) {
        # Pre-built images: pull arc53/docsgpt:<tag>-docling instead of the
        # slim default (about 1.5 GB more to download).
        Write-EnvValue DOCSGPT_IMAGE_VARIANT "-docling"
        Write-ColorText "OCR enabled. The -docling image variant will be pulled (tesseract, docling layout engine and its models included). For a DeepSeek-OCR endpoint instead, set OCR_ENGINE=deepseek in .env (local Ollama by default; OCR_DEEPSEEK_PROVIDER=novita or deepinfra plus OCR_DEEPSEEK_API_KEY for a hosted API)." -ForegroundColor "Green"
        return
    }
    # Bakes tesseract into the locally built images (docker compose
    # --env-file .env build).
    Write-EnvValue INSTALL_TESSERACT "true"
    Write-ColorText "OCR enabled. tesseract will be built into the images (INSTALL_TESSERACT=true); for a DeepSeek-OCR endpoint instead, set OCR_ENGINE=deepseek in .env (local Ollama by default; OCR_DEEPSEEK_PROVIDER=novita or deepinfra plus OCR_DEEPSEEK_API_KEY for a hosted API)." -ForegroundColor "Green"
    $docling_ocr = Read-Host "Also install the Docling layout engine for OCR (better tables/reading order, several GB heavier)? (y/N)"
    if ($docling_ocr -eq "y" -or $docling_ocr -eq "Y") {
        # Locally built images include docling via this build arg; it becomes
        # the OCR backend automatically (OCR_BACKEND=auto).
        Write-EnvValue INSTALL_DOCLING "true"
        Write-ColorText "Docling will be built into locally built images (docker compose --env-file .env build)." -ForegroundColor "Green"
    }
}

# Text-to-Speech configuration
function Configure-TTS {
    Write-Host ""
    Write-ColorText "Text-to-Speech Configuration" -ForegroundColor "White" -Bold
    Write-ColorText "Choose TTS provider:" -ForegroundColor "White"
    Write-ColorText "1) Google TTS (default, free)" -ForegroundColor "Yellow"
    Write-ColorText "2) ElevenLabs" -ForegroundColor "Yellow"
    Write-ColorText "b) Back" -ForegroundColor "Yellow"
    Write-Host ""
    $tts_choice = Read-Host "Choose option (1-2, or b)"

    switch ($tts_choice) {
        "1" {
            Write-EnvValue TTS_PROVIDER "google_tts"
            Write-ColorText "TTS set to Google TTS." -ForegroundColor "Green"
        }
        "2" {
            Write-EnvValue TTS_PROVIDER "elevenlabs"
            $elevenlabs_key = Read-Host "Enter ElevenLabs API key"
            if ($elevenlabs_key) { Write-EnvValue ELEVENLABS_API_KEY "$elevenlabs_key" }
            Write-ColorText "TTS set to ElevenLabs." -ForegroundColor "Green"
        }
        {$_ -eq "b" -or $_ -eq "B"} { return }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
}

# Generate INTERNAL_KEY for worker-to-backend auth if not already present
function Ensure-InternalKey {
    # A rerun carries over the one in the .env it overwrites, so the worker keeps working.
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    if ($content -notmatch "(?m)^INTERNAL_KEY=") {
        $internal_key = $script:PREVIOUS_INTERNAL_KEY
        if ([string]::IsNullOrEmpty($internal_key)) { $internal_key = New-HexSecret }
        Write-EnvRaw INTERNAL_KEY $internal_key
    }
}

# Generate JWT_SECRET_KEY, shared by the backend and worker containers, if not already present.
# A rerun carries over the one in the .env it overwrites: a new key would sign everyone out and,
# under session_jwt, leave their data behind.
function Ensure-JwtSecretKey {
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    if ($content -notmatch "(?m)^JWT_SECRET_KEY=") {
        $jwt_key = $script:PREVIOUS_JWT_SECRET_KEY
        if ([string]::IsNullOrEmpty($jwt_key)) { $jwt_key = New-HexSecret }
        Write-EnvRaw JWT_SECRET_KEY $jwt_key
    }
}

# Generate ENCRYPTION_SECRET_KEY, which seals stored connector, MCP and tool credentials. A key
# is never replaced: credentials already stored are sealed with it. A rerun carries it over from
# the .env it overwrites (with ENCRYPTION_SECRET_KEY_PREVIOUS, while a rotation is unfinished), and
# an install whose .env had none keeps the default rather than lose the credentials it may already
# hold under it. A new key keeps the default as the previous one: a Docker volume kept from an
# earlier install may hold credentials sealed with it.
function Ensure-EncryptionKey {
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    $has_previous = $content -match "(?m)^ENCRYPTION_SECRET_KEY_PREVIOUS="
    if (-not $has_previous -and -not [string]::IsNullOrEmpty($script:PREVIOUS_ENCRYPTION_KEY_PREVIOUS)) {
        Write-EnvRaw ENCRYPTION_SECRET_KEY_PREVIOUS $script:PREVIOUS_ENCRYPTION_KEY_PREVIOUS
        $has_previous = $true
    }
    if ($content -match "(?m)^ENCRYPTION_SECRET_KEY=") {
        return
    }
    if (-not [string]::IsNullOrEmpty($script:PREVIOUS_ENCRYPTION_KEY)) {
        Write-EnvRaw ENCRYPTION_SECRET_KEY $script:PREVIOUS_ENCRYPTION_KEY
    } elseif ($script:HAD_ENV_FILE) {
        Write-ColorText "ENCRYPTION_SECRET_KEY was not generated: this install may already hold credentials sealed with" -ForegroundColor "Yellow"
        Write-ColorText "the default key. To set one, see https://docs.docsgpt.cloud/Deploying/Security#secrets" -ForegroundColor "Yellow"
    } else {
        Write-EnvRaw ENCRYPTION_SECRET_KEY (New-HexSecret)
        if (-not $has_previous) { Write-EnvRaw ENCRYPTION_SECRET_KEY_PREVIOUS "default-docsgpt-encryption-key" }
        Write-ColorText "Generated ENCRYPTION_SECRET_KEY. ENCRYPTION_SECRET_KEY_PREVIOUS keeps credentials a Docker volume from an" -ForegroundColor "White"
        Write-ColorText "earlier install stored under the public default readable. Once DocsGPT is running, reseal them with" -ForegroundColor "White"
        Write-ColorText "  docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" exec backend python -m docsgpt connectors reencrypt" -ForegroundColor "White"
        Write-ColorText "then remove ENCRYPTION_SECRET_KEY_PREVIOUS from .env once it reports nothing unreadable." -ForegroundColor "White"
    }
}

# This machine's address on its network (the one a default route leaves from), or "localhost"
function Get-LanIp {
    try {
        $probe = New-Object System.Net.Sockets.Socket([System.Net.Sockets.AddressFamily]::InterNetwork, [System.Net.Sockets.SocketType]::Dgram, [System.Net.Sockets.ProtocolType]::Udp)
        try {
            $probe.Connect("192.0.2.1", 80)
            return $probe.LocalEndPoint.Address.ToString()
        } finally {
            $probe.Dispose()
        }
    } catch {
        return "localhost"
    }
}

# Ask whether other machines may reach DocsGPT; by default its ports are bound to 127.0.0.1
function Configure-NetworkAccess {
    Write-Host ""
    Write-ColorText "DocsGPT is reachable from this computer only (its ports are bound to 127.0.0.1)." -ForegroundColor "White"
    $expose_network = Read-Host "Make it reachable from other machines on your network? (y/N)"
    if ($expose_network -ne "y" -and $expose_network -ne "Y") {
        return
    }
    Write-EnvValue DOCSGPT_BIND "0.0.0.0"
    # The backend builds agent image, webhook, device pairing and MCP OAuth callback URLs from API_URL,
    # which otherwise points at localhost. The worker keeps http://backend:7091 from the compose file.
    $default_api_url = if ([string]::IsNullOrEmpty($script:PREVIOUS_API_URL)) { "http://$(Get-LanIp):7091" } else { $script:PREVIOUS_API_URL }
    $api_url = Read-Host "Address other machines open DocsGPT at (leave empty for $default_api_url)"
    if ([string]::IsNullOrWhiteSpace($api_url)) { $api_url = $default_api_url }
    $api_url = $api_url.Trim().TrimEnd("/")
    Write-EnvValue API_URL "$api_url"
    Write-Host ""
    Write-ColorText "Warning: anyone who can reach this machine can use DocsGPT and your model API key." -ForegroundColor "Yellow" -Bold
    Write-ColorText "Without authentication there is no sign-in: every visitor shares one account, with its documents," -ForegroundColor "Yellow"
    Write-ColorText "agents and connected services. Traffic is plain HTTP, so put a TLS proxy in front of it outside a" -ForegroundColor "Yellow"
    Write-ColorText "trusted network. Checklist: https://docs.docsgpt.cloud/Deploying/Security" -ForegroundColor "Yellow"
    Write-ColorText "From other machines, open $api_url (the UI on 5173 calls the API on localhost)." -ForegroundColor "White"
    Write-Host ""
    $auth_now = Read-Host "Set up authentication now? (Y/n)"
    if ($auth_now -eq "n" -or $auth_now -eq "N") {
        Write-ColorText "No authentication set. Set AUTH_TYPE in .env before anyone else can reach this machine." -ForegroundColor "Yellow"
        return
    }
    Configure-Auth
    $content = if (Test-Path $ENV_FILE) { Get-Content $ENV_FILE -Raw } else { "" }
    if ($content -notmatch "(?m)^AUTH_TYPE=") {
        Write-ColorText "No authentication set. Set AUTH_TYPE in .env before anyone else can reach this machine." -ForegroundColor "Yellow"
    }
}

# Main advanced settings menu
function Prompt-AdvancedSettings {
    Ensure-VectorStore
    Ensure-InternalKey
    Ensure-JwtSecretKey
    Ensure-EncryptionKey
    Configure-NetworkAccess
    Write-Host ""
    $configure_advanced = Read-Host "Would you like to configure advanced settings? (y/N)"
    if ($configure_advanced -ne "y" -and $configure_advanced -ne "Y") {
        return
    }

    while ($true) {
        Write-Host ""
        Write-ColorText "Advanced Settings" -ForegroundColor "White" -Bold
        $current_store = ConvertFrom-EnvValue (Get-PreviousEnvValue "VECTOR_STORE")
        if ([string]::IsNullOrEmpty($current_store)) { $current_store = "faiss" }
        Write-ColorText "1) Vector Store         (now: $current_store)" -ForegroundColor "Yellow"
        Write-ColorText "2) Embeddings           (default: HuggingFace local)" -ForegroundColor "Yellow"
        Write-ColorText "3) Authentication       (default: none)" -ForegroundColor "Yellow"
        Write-ColorText "4) Integrations         (Google Drive, GitHub)" -ForegroundColor "Yellow"
        Write-ColorText "5) Document Processing  (PDF as image, OCR)" -ForegroundColor "Yellow"
        Write-ColorText "6) Text-to-Speech       (default: Google TTS)" -ForegroundColor "Yellow"
        Write-ColorText "s) Save and Continue with Docker setup" -ForegroundColor "Yellow"
        Write-Host ""
        $adv_choice = Read-Host "Choose option (1-6, or s)"

        switch ($adv_choice) {
            "1" { Configure-VectorStore }
            "2" { Configure-Embeddings }
            "3" { Configure-Auth }
            "4" { Configure-Integrations }
            "5" { Configure-DocProcessing }
            "6" { Configure-TTS }
            {$_ -eq "s" -or $_ -eq "S"} { break }
            default {
                Write-Host ""
                Write-ColorText "Invalid choice." -ForegroundColor "Red"
                Start-Sleep -Seconds 1
            }
        }
    }
}

# 1) Use DocsGPT Public API Endpoint (simple and free)
function Use-DocsPublicAPIEndpoint {
    Write-Host ""
    Write-ColorText "Setting up DocsGPT Public API Endpoint..." -ForegroundColor "White"
    
    # Create .env file
    Reset-EnvFile
    Write-EnvValue LLM_PROVIDER "docsgpt"
    Write-EnvValue VITE_API_STREAMING "true"
    
    Write-ColorText ".env file configured for DocsGPT Public API." -ForegroundColor "Green"

    Prompt-AdvancedSettings

    # Start Docker if needed
    $dockerRunning = Check-AndStartDocker
    if (-not $dockerRunning) {
        Write-ColorText "Docker is required but could not be started. Please start Docker Desktop manually and try again." -ForegroundColor "Red"
        return
    }

    Write-Host ""
    Write-ColorText "Starting Docker Compose..." -ForegroundColor "White"
    
    # Run Docker compose commands
    try {
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" pull
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose pull failed with exit code $LASTEXITCODE"
        }
        
        # Locally built images must be rebuilt rather than reused:
        # INSTALL_TESSERACT and INSTALL_DOCLING are build args, so a rerun that
        # switches OCR on would otherwise keep the image built without them.
        $up_args = @("up", "-d")
        if ($COMPOSE_FILE -eq $COMPOSE_FILE_LOCAL) {
            $up_args = @("up", "--build", "-d")
        }
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" @up_args
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose up failed with exit code $LASTEXITCODE"
        }
        
        Write-Host ""
        Write-ColorText "DocsGPT is now running on http://localhost:5173" -ForegroundColor "Green"
        Write-ColorText "You can stop the application by running: docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" down" -ForegroundColor "Yellow"
    }
    catch {
        Write-Host ""
        Write-ColorText "Error starting Docker Compose: $_" -ForegroundColor "Red"
        Write-ColorText "Please ensure Docker Compose is installed and in your PATH." -ForegroundColor "Red"
        Write-ColorText "Refer to Docker documentation for installation instructions: https://docs.docker.com/compose/install/" -ForegroundColor "Red"
        exit 1  # Exit script with error
    }
}

# 2) Serve Local (with Ollama)
function Serve-LocalOllama {
    $script:model_name = ""
    $default_model = "llama3.2:1b"
    $docker_compose_file_suffix = ""
    
    function Get-ModelNameOllama {
        $model_name_input = Read-Host "Enter Ollama Model Name (press Enter for default: $default_model (1.3GB))"
        if ([string]::IsNullOrEmpty($model_name_input)) {
            $script:model_name = $default_model
        } else {
            $script:model_name = $model_name_input
        }
    }

    while ($true) {
        Clear-Host
        Prompt-OllamaOptions
        
        switch ($ollama_choice) {
            "1" {  # CPU
                $docker_compose_file_suffix = "cpu"
                Get-ModelNameOllama
                break
            }
            "2" {  # GPU
                Write-Host ""
                Write-ColorText "For this option to work correctly you need to have a supported GPU and configure Docker to utilize it." -ForegroundColor "Yellow"
                Write-ColorText "Refer to: https://hub.docker.com/r/ollama/ollama for more information." -ForegroundColor "Yellow"
                $confirm_gpu = Read-Host "Continue with GPU setup? (y/b)"
                
                if ($confirm_gpu -eq "y" -or $confirm_gpu -eq "Y") {
                    $docker_compose_file_suffix = "gpu"
                    Get-ModelNameOllama
                    break
                } 
                elseif ($confirm_gpu -eq "b" -or $confirm_gpu -eq "B") {
                    $script:ollama_choice = "b"
                    Clear-Host
                    return
                } 
                else {
                    Write-Host ""
                    Write-ColorText "Invalid choice. Please choose y or b." -ForegroundColor "Red"
                    Start-Sleep -Seconds 1
                }
            }
            "b" { Clear-Host; return }
            "B" { Clear-Host; return }
            default {
                Write-Host ""
                Write-ColorText "Invalid choice. Please choose 1-2, or b." -ForegroundColor "Red"
                Start-Sleep -Seconds 1
            }
        }
        
        if (-not [string]::IsNullOrEmpty($docker_compose_file_suffix)) {
            break
        }
    }

    Write-Host ""
    Write-ColorText "Configuring for Ollama ($($docker_compose_file_suffix.ToUpper()))..." -ForegroundColor "White"
    
    # Create .env file
    Reset-EnvFile
    Write-EnvValue API_KEY "xxxx"
    Write-EnvValue LLM_PROVIDER "openai"
    Write-EnvValue LLM_NAME "$model_name"
    Write-EnvValue VITE_API_STREAMING "true"
    Write-EnvValue OPENAI_BASE_URL "http://ollama:11434/v1"
    Write-EnvValue EMBEDDINGS_NAME "ibm-granite/granite-embedding-311m-multilingual-r2"
    
    Write-ColorText ".env file configured for Ollama ($($docker_compose_file_suffix.ToUpper()))." -ForegroundColor "Green"
    Write-ColorText "Note: MODEL_NAME is set to '$model_name'. You can change it later in the .env file." -ForegroundColor "Yellow"

    Prompt-AdvancedSettings

    # Start Docker if needed
    $dockerRunning = Check-AndStartDocker
    if (-not $dockerRunning) {
        Write-ColorText "Docker is required but could not be started. Please start Docker Desktop manually and try again." -ForegroundColor "Red"
        return
    }

    # Setup compose file paths
    $optional_compose = Join-Path -Path (Split-Path -Parent $COMPOSE_FILE) -ChildPath "optional\docker-compose.optional.ollama-$docker_compose_file_suffix.yaml"
    
    try {
        Write-Host ""
        Write-ColorText "Starting Docker Compose with Ollama ($docker_compose_file_suffix)..." -ForegroundColor "White"
        
        # Pull the containers
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f "$optional_compose" pull
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose pull failed with exit code $LASTEXITCODE"
        }
        
        # Start the containers
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f "$optional_compose" up -d
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose up failed with exit code $LASTEXITCODE"
        }
        
        # Wait for Ollama container to be ready
        Write-ColorText "Waiting for Ollama container to be ready..." -ForegroundColor "White"
        $ollamaReady = $false
        $maxAttempts = 30  # Maximum number of attempts (30 x 5 seconds = 2.5 minutes)
        $attempts = 0
        
        while (-not $ollamaReady -and $attempts -lt $maxAttempts) {
            $containerStatus = & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f "$optional_compose" ps --services --filter "status=running" --format "{{.Service}}"
            
            if ($containerStatus -like "*ollama*") {
                $ollamaReady = $true
                Write-ColorText "Ollama container is running." -ForegroundColor "Green"
            } else {
                Write-Host "Ollama container not yet ready, waiting... (Attempt $($attempts+1)/$maxAttempts)"
                Start-Sleep -Seconds 5
                $attempts++
            }
        }
        
        if (-not $ollamaReady) {
            Write-ColorText "Ollama container did not start within the expected time. Please check Docker logs for errors." -ForegroundColor "Red"
            return
        }
        
        # Pull the Ollama model
        Write-ColorText "Pulling $model_name model for Ollama..." -ForegroundColor "White"
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f "$optional_compose" exec -it ollama ollama pull "$model_name"
        
        Write-Host ""
        Write-ColorText "DocsGPT is now running with Ollama ($docker_compose_file_suffix) on http://localhost:5173" -ForegroundColor "Green"
        Write-ColorText "You can stop the application by running: docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" -f `"$optional_compose`" down" -ForegroundColor "Yellow"
    }
    catch {
        Write-Host ""
        Write-ColorText "Error running Docker Compose: $_" -ForegroundColor "Red"
        Write-ColorText "Please ensure Docker Compose is installed and in your PATH." -ForegroundColor "Red"
        Write-ColorText "Refer to Docker documentation for installation instructions: https://docs.docker.com/compose/install/" -ForegroundColor "Red"
        exit 1
    }
}

# 3) Connect Local Inference Engine
function Connect-LocalInferenceEngine {
    $script:engine_name = ""
    $script:openai_base_url = ""
    $script:model_name = ""
    
    # DocsGPT registers no model for the server without a name, so one is required. Use the name the
    # server serves (for Ollama, e.g. llama3.2:1b); separate several with commas.
    function Get-ModelName {
        $script:model_name = ""
        while ([string]::IsNullOrWhiteSpace($script:model_name)) {
            $script:model_name = (Read-Host "Enter Model Name as your server names it (required; comma-separate several)").Trim()
            if ([string]::IsNullOrWhiteSpace($script:model_name)) {
                Write-ColorText "A model name is required." -ForegroundColor "Red"
            }
        }
    }

    while ($true) {
        Clear-Host
        Prompt-LocalInferenceEngineOptions
        
        switch ($engine_choice) {
            "1" {  # LLaMa.cpp
                $script:engine_name = "LLaMa.cpp"
                $script:openai_base_url = "http://host.docker.internal:8000/v1"
                Get-ModelName
                break
            }
            "2" {  # Ollama
                $script:engine_name = "Ollama"
                $script:openai_base_url = "http://host.docker.internal:11434/v1"
                Get-ModelName
                break
            }
            "3" {  # TGI
                $script:engine_name = "TGI"
                $script:openai_base_url = "http://host.docker.internal:8080/v1"
                Get-ModelName
                break
            }
            "4" {  # SGLang
                $script:engine_name = "SGLang"
                $script:openai_base_url = "http://host.docker.internal:30000/v1"
                Get-ModelName
                break
            }
            "5" {  # vLLM
                $script:engine_name = "vLLM"
                $script:openai_base_url = "http://host.docker.internal:8000/v1"
                Get-ModelName
                break
            }
            "6" {  # Aphrodite
                $script:engine_name = "Aphrodite"
                $script:openai_base_url = "http://host.docker.internal:2242/v1"
                Get-ModelName
                break
            }
            "7" {  # FriendliAI
                $script:engine_name = "FriendliAI"
                $script:openai_base_url = "http://host.docker.internal:8997/v1"
                Get-ModelName
                break
            }
            "8" {  # LMDeploy
                $script:engine_name = "LMDeploy"
                $script:openai_base_url = "http://host.docker.internal:23333/v1"
                Get-ModelName
                break
            }
            "b" { Clear-Host; return }
            "B" { Clear-Host; return }
            default {
                Write-Host ""
                Write-ColorText "Invalid choice. Please choose 1-8, or b." -ForegroundColor "Red"
                Start-Sleep -Seconds 1
            }
        }
        
        if (-not [string]::IsNullOrEmpty($script:engine_name)) {
            break
        }
    }

    Write-Host ""
    Write-ColorText "Configuring for Local Inference Engine: $engine_name..." -ForegroundColor "White"
    
    # Create .env file
    Reset-EnvFile
    Write-EnvValue API_KEY "None"
    Write-EnvValue LLM_PROVIDER "openai"
    Write-EnvValue LLM_NAME "$model_name"
    Write-EnvValue VITE_API_STREAMING "true"
    Write-EnvValue OPENAI_BASE_URL "$openai_base_url"
    Write-EnvValue EMBEDDINGS_NAME "ibm-granite/granite-embedding-311m-multilingual-r2"
    
    Write-ColorText ".env file configured for $engine_name with OpenAI API format." -ForegroundColor "Green"
    Write-ColorText "Note: MODEL_NAME is set to '$model_name'. You can change it later in the .env file." -ForegroundColor "Yellow"

    Prompt-AdvancedSettings

    # Start Docker if needed
    $dockerRunning = Check-AndStartDocker
    if (-not $dockerRunning) {
        Write-ColorText "Docker is required but could not be started. Please start Docker Desktop manually and try again." -ForegroundColor "Red"
        return
    }

    try {
        Write-Host ""
        Write-ColorText "Starting Docker Compose..." -ForegroundColor "White"
        
        # Pull the containers
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" pull
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose pull failed with exit code $LASTEXITCODE"
        }
        
        # Start the containers
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose up failed with exit code $LASTEXITCODE"
        }
        
        Write-Host ""
        Write-ColorText "DocsGPT is now configured to connect to $engine_name at $openai_base_url" -ForegroundColor "Green"
        Write-ColorText "Ensure your $engine_name inference server is running at that address" -ForegroundColor "Yellow"
        Write-Host ""
        Write-ColorText "DocsGPT is running at http://localhost:5173" -ForegroundColor "Green"
        Write-ColorText "You can stop the application by running: docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" down" -ForegroundColor "Yellow"
    }
    catch {
        Write-Host ""
        Write-ColorText "Error running Docker Compose: $_" -ForegroundColor "Red"
        Write-ColorText "Please ensure Docker Compose is installed and in your PATH." -ForegroundColor "Red"
        Write-ColorText "Refer to Docker documentation for installation instructions: https://docs.docker.com/compose/install/" -ForegroundColor "Red"
        exit 1
    }
}

# 4) Connect Cloud API Provider
function Connect-CloudAPIProvider {
    $script:provider_name = ""
    $script:llm_name = ""
    $script:model_name = ""
    $script:api_key = ""
    
    function Get-APIKey {
        Write-ColorText "Your API key will be stored locally in the .env file and will not be sent anywhere else" -ForegroundColor "Yellow"
        $script:api_key = Read-Host "Please enter your API key"
    }

    while ($true) {
        Clear-Host
        Prompt-CloudAPIProviderOptions
        
        switch ($provider_choice) {
            "1" {  # OpenAI
                $script:provider_name = "OpenAI"
                $script:llm_name = "openai"
                $script:model_name = "gpt-5.5"
                Get-APIKey
                break
            }
            "2" {  # Google
                $script:provider_name = "Google Gemini (AI Studio API key)"
                $script:llm_name = "google"
                $script:model_name = "gemini-3.5-flash"
                Get-APIKey
                break
            }
            "3" {  # Anthropic
                $script:provider_name = "Anthropic (Claude)"
                $script:llm_name = "anthropic"
                $script:model_name = "claude-sonnet-4-6"
                Get-APIKey
                break
            }
            "4" {  # Groq
                $script:provider_name = "Groq"
                $script:llm_name = "groq"
                $script:model_name = "llama-3.1-8b-instant" 
                Get-APIKey
                break
            }
            "5" {  # Novita
                $script:provider_name = "Novita"
                $script:llm_name = "novita"
                $script:model_name = "moonshotai/kimi-k2.6"
                Get-APIKey
                break
            }
            "b" { Clear-Host; return }
            "B" { Clear-Host; return }
            default {
                Write-Host ""
                Write-ColorText "Invalid choice. Please choose 1-5, or b." -ForegroundColor "Red"
                Start-Sleep -Seconds 1
            }
        }
        
        if (-not [string]::IsNullOrEmpty($script:provider_name)) {
            break
        }
    }

    Write-Host ""
    Write-ColorText "Configuring for Cloud API Provider: $provider_name..." -ForegroundColor "White"
    
    # Create .env file
    Reset-EnvFile
    Write-EnvValue API_KEY "$api_key"
    Write-EnvValue LLM_PROVIDER "$llm_name"
    Write-EnvValue LLM_NAME "$model_name"
    Write-EnvValue VITE_API_STREAMING "true"

    Write-ColorText ".env file configured for $provider_name." -ForegroundColor "Green"

    Prompt-AdvancedSettings

    # Start Docker if needed
    $dockerRunning = Check-AndStartDocker
    if (-not $dockerRunning) {
        Write-ColorText "Docker is required but could not be started. Please start Docker Desktop manually and try again." -ForegroundColor "Red"
        return
    }

    try {
        Write-Host ""
        Write-ColorText "Starting Docker Compose..." -ForegroundColor "White"

        # Run Docker compose commands
        & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" pull
        if ($LASTEXITCODE -ne 0) {
            throw "Docker compose pull failed with exit code $LASTEXITCODE"
        }

         & docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d

        Write-Host ""
        Write-ColorText "DocsGPT is now configured to use $provider_name on http://localhost:5173" -ForegroundColor "Green"
        Write-ColorText "You can stop the application by running: docker compose --env-file `"$ENV_FILE`" -f `"$COMPOSE_FILE`" down" -ForegroundColor "Yellow"
    }
    catch {
        Write-Host ""
        Write-ColorText "Error running Docker Compose: $_" -ForegroundColor "Red"
        Write-ColorText "Please ensure Docker Compose is installed and in your PATH." -ForegroundColor "Red"
        Write-ColorText "Refer to Docker documentation for installation instructions: https://docs.docker.com/compose/install/" -ForegroundColor "Red"
        exit 1
    }
}

# Main script execution
Animate-Dino

# Check if .env file exists and is not empty
# The value of KEY in the existing .env, or "" when it has none
function Get-PreviousEnvValue {
    param([string]$Key)
    $line = Get-Content $ENV_FILE | Where-Object { $_.StartsWith("$Key=") } | Select-Object -Last 1
    if ($line) { return $line.Substring($Key.Length + 1) }
    return ""
}

$script:PREVIOUS_ENCRYPTION_KEY = ""
$script:PREVIOUS_ENCRYPTION_KEY_PREVIOUS = ""
$script:PREVIOUS_JWT_SECRET_KEY = ""
$script:PREVIOUS_INTERNAL_KEY = ""
$script:PREVIOUS_API_URL = ""
$script:PREVIOUS_VECTOR_STORE = ""
$script:PREVIOUS_STORE_SETTINGS = @()
$script:HAD_ENV_FILE = $false
if ((Test-Path $ENV_FILE) -and ((Get-Item $ENV_FILE).Length -gt 0)) {
    $script:HAD_ENV_FILE = $true
    # Carried into the new .env: stored credentials are sealed with the encryption key, tokens
    # are signed with the JWT key, and a running worker holds the internal key.
    $script:PREVIOUS_ENCRYPTION_KEY = Get-PreviousEnvValue "ENCRYPTION_SECRET_KEY"
    $script:PREVIOUS_ENCRYPTION_KEY_PREVIOUS = Get-PreviousEnvValue "ENCRYPTION_SECRET_KEY_PREVIOUS"
    $script:PREVIOUS_JWT_SECRET_KEY = Get-PreviousEnvValue "JWT_SECRET_KEY"
    $script:PREVIOUS_INTERNAL_KEY = Get-PreviousEnvValue "INTERNAL_KEY"
    # Offered again as the public address if DocsGPT is exposed on this run too.
    $script:PREVIOUS_API_URL = ConvertFrom-EnvValue (Get-PreviousEnvValue "API_URL")
    # Kept: the sources are in that store.
    $script:PREVIOUS_VECTOR_STORE = Get-PreviousEnvValue "VECTOR_STORE"
    $script:PREVIOUS_STORE_SETTINGS = @(Get-Content $ENV_FILE | Where-Object {
        $_ -cmatch '^(QDRANT_[A-Z0-9_]+|PGVECTOR_[A-Z0-9_]+|MILVUS_[A-Z0-9_]+|ELASTIC_[A-Z0-9_]+|MONGO_URI|OCEANBASE_URI|OCEANBASE_TABLE_NAME|EXTRAS)='
    })
    Write-Host ""
    Write-ColorText "Warning: An existing .env file was found with the following settings:" -ForegroundColor "Yellow" -Bold
    $envLines = Get-Content $ENV_FILE
    $envLines | Select-Object -First 3 | ForEach-Object { Write-Host "  $_" }
    if ($envLines.Count -gt 3) {
        Write-Host "  ... and $($envLines.Count - 3) more lines"
    }
    Write-Host ""
    Write-ColorText "Its INTERNAL_KEY, JWT_SECRET_KEY, ENCRYPTION_SECRET_KEY (with any ENCRYPTION_SECRET_KEY_PREVIOUS), VECTOR_STORE with its connection settings, and EXTRAS are kept." -ForegroundColor "White"
    $confirm_overwrite = Read-Host "Running setup will overwrite this file. Continue? (y/N)"
    if ($confirm_overwrite -ne "y" -and $confirm_overwrite -ne "Y") {
        Write-ColorText "Setup cancelled. Your .env file was not modified." -ForegroundColor "Green"
        exit 0
    }
}

while ($true) {
    Clear-Host
    Prompt-MainMenu
    
    $exitLoop = $false  # Add this flag
    
    switch ($main_choice) {
        "1" { 
            $COMPOSE_FILE = $COMPOSE_FILE_HUB
            Use-DocsPublicAPIEndpoint
            $exitLoop = $true  # Set flag to true on completion
            break 
        }
        "2" { 
            Serve-LocalOllama
            if ($ollama_choice -ne "b" -and $ollama_choice -ne "B") {
                $exitLoop = $true
            }
            break 
        }
        "3" { 
            Connect-LocalInferenceEngine
            if ($engine_choice -ne "b" -and $engine_choice -ne "B") {
                $exitLoop = $true
            }
            break 
        }
        "4" { 
            Connect-CloudAPIProvider
            if ($provider_choice -ne "b" -and $provider_choice -ne "B") {
                $exitLoop = $true
            }
            break 
        }
        "5" {
            Write-Host ""
            Write-ColorText "You have selected to build images locally. This is recommended for developers or if you want to test local changes." -ForegroundColor "Yellow"
            $COMPOSE_FILE = $COMPOSE_FILE_LOCAL
            Use-DocsPublicAPIEndpoint
            $exitLoop = $true
            break
        }
        default {
            Write-Host ""
            Write-ColorText "Invalid choice. Please choose 1-5." -ForegroundColor "Red"
            Start-Sleep -Seconds 1
        }
    }
    if ($exitLoop) {
        break
    }
}

Write-Host ""
Write-ColorText "DocsGPT Setup Complete." -ForegroundColor "Green"

exit 0
