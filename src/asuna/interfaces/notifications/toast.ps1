# Script ESTATICO de ASUNA para toasts de Windows (WinRT).
# Decision 5 del usuario: el contenido llega EXCLUSIVAMENTE como parametros
# (-Title/-Body/-Tag), jamas concatenado a este codigo. Los textos se
# insertan como NODOS DE TEXTO del XML (CreateTextNode), nunca como XML
# crudo: comillas, subexpresiones, backticks o cualquier orden dentro del
# contenido son datos inertes (este script no evalua expresiones
# dinamicas). El Tag/Group estables permiten que una repeticion SUSTITUYA
# la notificacion anterior (decision 4).
param(
    [Parameter(Mandatory = $true)][string]$Title,
    [Parameter(Mandatory = $true)][string]$Body,
    [Parameter(Mandatory = $true)][string]$Tag
)

$ErrorActionPreference = "Stop"

[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime]

$appId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
    [Windows.UI.Notifications.ToastTemplateType]::ToastText02
)
$texts = $template.GetElementsByTagName("text")
$null = $texts.Item(0).AppendChild($template.CreateTextNode($Title))
$null = $texts.Item(1).AppendChild($template.CreateTextNode($Body))

$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$toast.Tag = $Tag
$toast.Group = "asuna-reminders"

[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
exit 0
