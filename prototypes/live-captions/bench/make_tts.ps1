param(
    [Parameter(Mandatory = $true)][string]$Sentences,
    [Parameter(Mandatory = $true)][string]$OutDir,
    [int]$Rate = 3
)
# One 16 kHz mono WAV per line of $Sentences, spoken by the default Windows voice.
# Rate: -10 (slow) .. 10 (fast). 0 is about 150-170 words per minute.
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$synth.Rate = $Rate
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
    16000,
    [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono)
New-Item -ItemType Directory -Force $OutDir | Out-Null
$lines = Get-Content $Sentences -Encoding UTF8 | Where-Object { $_.Trim() }
$i = 0
foreach ($line in $lines) {
    $synth.SetOutputToWaveFile((Join-Path $OutDir ("s{0:D2}.wav" -f $i)), $format)
    $synth.Speak($line)
    $synth.SetOutputToNull()
    $i++
}
Write-Output ("voice=" + $synth.Voice.Name + " rate=" + $Rate + " sentences=" + $i)
$synth.Dispose()
