/*
  AIBF curated rules. Static text matching only; nothing is executed.
  These rules flag patterns for a person to read. A match is a lead, not proof of malware.
*/

rule AIBF_EICAR_Test_File : test
{
    meta:
        description = "The EICAR anti-malware test string (harmless, used to test scanners)"
    strings:
        $e = "EICAR-STANDARD-ANTIVIRUS-TEST-FILE"
    condition:
        $e
}

rule AIBF_Ransomware_Note_And_Encryption : ransomware
{
    meta:
        description = "Ransom note wording together with an encrypted-file extension"
    strings:
        $n1 = "your files have been encrypted" nocase
        $n2 = "your files are encrypted" nocase
        $d1 = "decrypt your files" nocase
        $x1 = ".locked" nocase
        $x2 = ".encrypted" nocase
    condition:
        any of ($n*) and (any of ($d*) or any of ($x*))
}

rule AIBF_Credential_Stealer_Browser_Data : stealer
{
    meta:
        description = "Code that names browser credential or cookie stores together with a wallet file"
    strings:
        $b1 = "Login Data" nocase
        $b2 = "cookies.sqlite" nocase
        $b3 = "Local State" nocase
        $w1 = "wallet.dat" nocase
    condition:
        any of ($b*) and $w1
}

rule AIBF_Dropper_Download_And_Execute : dropper
{
    meta:
        description = "A download primitive next to an execute primitive"
    strings:
        $d1 = "DownloadString" nocase
        $d2 = "DownloadFile" nocase
        $d3 = "URLDownloadToFile" nocase
        $e1 = "Invoke-Expression" nocase
        $e2 = "Start-Process" nocase
    condition:
        any of ($d*) and any of ($e*)
}

rule AIBF_Crypto_Miner : miner
{
    meta:
        description = "Mining pool protocol or miner names"
    strings:
        $s1 = "stratum+tcp://" nocase
        $s2 = "stratum+ssl://" nocase
        $m1 = "xmrig" nocase
        $m2 = "cryptonight" nocase
    condition:
        any of them
}
