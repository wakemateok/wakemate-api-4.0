# WakeMate 問題回報：專案 Gmail 寄給自己

App 維持已登入的 `POST /feedback/`，不改登入方式、研究問卷或 APK。寄件人、收件人都固定為 wakemateok@gmail.com，使用者自己的 Gmail 不需要授權。回報不另存入 Postgres；寄件備份及收到的信由團隊信箱管理。請勿附病歷、身分資料或密碼。

## 管理者一次設定

1. 在團隊管理的獨立 Google Cloud 專案（例如 WakeMate Feedback）開啟 Gmail API。不要修改 Android App 使用的登入用戶端。
2. 在 Google Auth Platform 設定品牌、支援及聯絡信箱。一般 Gmail 帳號使用 External；Testing 階段把 wakemateok@gmail.com 列為測試使用者。在 Data Access 加入 `https://www.googleapis.com/auth/gmail.send`，不選讀取或修改信箱。
3. 在 Clients 建立 **Desktop app** OAuth 用戶端，把 Google 下載的 JSON 留在管理者的電腦，不要放入原始碼或共用雲端。桌面端使用 loopback 與 PKCE，不需設定 Render 回呼網址。
4. 在有 Python 3 的電腦，以獨立虛擬環境安裝 `google-auth-oauthlib>=1.2.2,<2`。執行 `python tools/authorize_feedback_gmail.py "下載的桌面用戶端.json"`。瀏覽器選專案信箱，只同意寄信。程式不會印出 token；它會指出本機使用者目錄下新產生的私密 JSON 路徑。
5. Render → WakeMate **API Web Service** → Environment：新增 `FEEDBACK_GMAIL_OAUTH_JSON`，將上一個步驟**新產生**的 JSON 全文貼為值，儲存並部署。不是 Google 原來下載的 JSON。不要把檔案、截圖或 refresh token 貼到聊天，也不要放進 APK。確認運作後妥善移除本機臨時副本。
6. 外部專案若停在 Testing，Gmail 的 refresh token 通常會在七天後到期。長期使用前請依 Google 的受眾、發布與驗證要求設定；變更後重新授權並替換 Render 的 JSON。撤銷授權或金鑰外洩時也要重新取得授權。

## 驗收

用已登入的 WakeMate 測試帳號提交一筆不含個資的回報，在內文放唯一識別字串。先看 App 是否回報服務接受，再用 **團隊 Gmail** 搜尋 `in:inbox "唯一識別字串"`；找不到則查垃圾郵件和所有郵件。寄件備份或 API 的 202 不能單獨證明進入收件匣。測試截圖請用無個資的圖片。

未設定授權、授權過期、Gmail 沒回傳郵件 ID 或服務逾時都不會回報成功；逾時的信件可能已送出，重送前可用識別字串查信。後端沿用每帳號每小時 5 次、截圖限 2 MiB 的規則。要停用寄信，可在 Google 撤銷該專案授權並清掉 Render 的設定。

官方資料：[寄信權限](https://developers.google.com/workspace/gmail/api/auth/scopes)、[桌面 OAuth](https://developers.google.com/identity/protocols/oauth2/native-app)、[憑證期限](https://developers.google.com/identity/protocols/oauth2#expiration)。
