import {useEffect, useState, type FormEvent, type ReactNode} from 'react';
import {Bell, Download, FileCheck, Files, Inbox, LayoutDashboard, LogOut, Send, ShieldCheck, Trash2, Upload, UserRound, X} from 'lucide-react';
import {downloadFile, getToken, request, setToken} from './api/http';
import type {DocumentItem, HistoryItem, Notification, Page, Paged, User, Verification} from './types';

const navigation: {page:Page; title:string; icon:typeof Files}[] = [
  {page:'dashboard', title:'Обзор', icon:LayoutDashboard},
  {page:'documents', title:'Мои документы', icon:Files},
  {page:'incoming', title:'Входящие', icon:Inbox},
  {page:'outgoing', title:'Отправленные', icon:Send},
  {page:'verify', title:'Проверка файла', icon:FileCheck},
  {page:'notifications', title:'Уведомления', icon:Bell},
  {page:'profile', title:'Профиль', icon:UserRound},
];

function Button({children, onClick, primary=false, danger=false, disabled=false, type='button'}:{children:ReactNode; onClick?:()=>void; primary?:boolean; danger?:boolean; disabled?:boolean; type?:'button'|'submit'}) {
  return <button type={type} className={`btn ${primary?'primary':''} ${danger?'danger':''}`} onClick={onClick} disabled={disabled}>{children}</button>;
}

function Modal({title, onClose, children}:{title:string; onClose:()=>void; children:ReactNode}) {
  return <div className="overlay" onMouseDown={event=>{if(event.target===event.currentTarget) onClose();}}>
    <section className="modal" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal-head"><h2>{title}</h2><button className="icon-btn" onClick={onClose} aria-label="Закрыть"><X size={18}/></button></div>
      {children}
    </section>
  </div>;
}

function formatSize(bytes:number) {
  return bytes < 1024 ? `${bytes} Б` : bytes < 1048576 ? `${(bytes/1024).toFixed(1)} КБ` : `${(bytes/1048576).toFixed(1)} МБ`;
}

function formatDate(value:string) {
  return new Date(value).toLocaleString('ru-RU');
}

function Status({document}:{document:DocumentItem}) {
  if(document.status==='DELETED') return <span className="tag bad">Удалён</span>;
  const state = document.registrationStatus;
  return <span className={`tag ${state==='CONFIRMED'?'ok':state==='FAILED'?'bad':'wait'}`}>
    {state==='CONFIRMED'?'Подтверждён':state==='FAILED'?'Ошибка':state==='CONFIRMING'?'Согласование':'Ожидает регистрации'}
  </span>;
}

function Auth({onSuccess, onError}:{onSuccess:(user:User, token:string)=>void; onError:(message:string)=>void}) {
  const [register, setRegister] = useState(false);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event:FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      if(register) {
        await request<User>('/api/auth/register','POST',JSON.stringify({name,email,password}));
      }
      const result = await request<{accessToken:string; user:User}>(
        '/api/auth/login','POST',JSON.stringify({email,password})
      );
      onSuccess(result.user,result.accessToken);
    } catch(error) {
      onError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return <div className="auth"><div className="auth-form">
    <div className="brand"><div className="brand-icon"><ShieldCheck size={24}/></div><b>fts<span>.</span></b></div>
    <h1>{register?'Создать аккаунт':'Вход в систему'}</h1>
    <p className="muted space">Безопасное хранение и передача файлов.</p>
    <form onSubmit={event=>void submit(event)}>
      {register&&<label>Имя<input required maxLength={120} value={name} onChange={event=>setName(event.target.value)}/></label>}
      <label>Email<input type="email" required value={email} onChange={event=>setEmail(event.target.value)}/></label>
      <label>Пароль<input type="password" required minLength={register?8:1} value={password} onChange={event=>setPassword(event.target.value)}/></label>
      <Button primary type="submit" disabled={busy}>{busy?'Подождите…':register?'Зарегистрироваться':'Войти'}</Button>
    </form>
    <p className="space muted">{register?'Уже есть аккаунт?':'Нет аккаунта?'} <button className="text-button" onClick={()=>setRegister(!register)}>{register?'Войти':'Регистрация'}</button></p>
  </div><div className="auth-hero"><ShieldCheck size={70}/><h1>Ваши документы в одном месте.</h1><p>Загружайте файлы и предоставляйте доступ другим пользователям после регистрации хеша.</p></div></div>;
}

export default function App() {
  const [user, setUser] = useState<User|null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [page, setPage] = useState<Page>('dashboard');
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [total, setTotal] = useState(0);
  const [selected, setSelected] = useState<DocumentItem|null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [receivers, setReceivers] = useState<User[]>([]);
  const [receiverId, setReceiverId] = useState('');
  const [dialog, setDialog] = useState<'upload'|'document'|'share'|'delete'|null>(null);
  const [verifyId, setVerifyId] = useState('');
  const [verification, setVerification] = useState<Verification|null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [search, setSearch] = useState('');
  const [dark, setDark] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(()=>{
    const reset = () => {setUser(null); setPage('dashboard');};
    window.addEventListener('fts:unauthorized',reset);
    if(getToken()) {
      request<User>('/api/users/me').then(setUser).catch(()=>setToken(null)).finally(()=>setAuthLoading(false));
    } else setAuthLoading(false);
    return ()=>window.removeEventListener('fts:unauthorized',reset);
  },[]);

  useEffect(()=>{
    if(!user) return;
    let active = true;
    async function refresh() {
      try {
        if(page==='notifications') {
          const result = await request<{items:Notification[]}>('/api/notifications');
          if(active) setNotifications(result.items);
        } else if(page==='verify') {
          const [ownedResult,incomingResult] = await Promise.all([
            request<Paged<DocumentItem>>('/api/documents?pageSize=100'),
            request<Paged<DocumentItem>>('/api/documents/incoming?pageSize=100'),
          ]);
          const available = [...ownedResult.items,...incomingResult.items];
          if(active) setDocuments(available.filter((document,index)=>available.findIndex(item=>item.id===document.id)===index));
        } else if(page==='dashboard' || page==='documents' || page==='incoming' || page==='outgoing') {
          const suffix = page==='incoming'?'/incoming':page==='outgoing'?'/outgoing':'';
          const result = await request<Paged<DocumentItem>>(`/api/documents${suffix}?q=${encodeURIComponent(search)}&pageSize=100`);
          if(active) {setDocuments(result.items);setTotal(result.total);}
        }
      } catch(error) {
        if(active) setMessage((error as Error).message);
      }
    }
    void refresh();
    const interval = window.setInterval(()=>void refresh(),5000);
    return ()=>{active=false;window.clearInterval(interval);};
  },[user,page,search,revision]);

  useEffect(()=>{
    if(!message) return;
    const timer = window.setTimeout(()=>setMessage(''),4000);
    return ()=>window.clearTimeout(timer);
  },[message]);

  async function run(action:()=>Promise<unknown>, success:string) {
    setBusy(true);
    try {
      await action();
      setMessage(success);
      setRevision(value=>value+1);
      setDialog(null);
    } catch(error) {
      setMessage((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function openDocument(document:DocumentItem) {
    setSelected(document);
    setDialog('document');
    request<{items:HistoryItem[]}>(`/api/documents/${document.id}/history`)
      .then(result=>setHistory(result.items)).catch(error=>setMessage(error.message));
  }

  function signOut() {
    setToken(null);
    setUser(null);
    setPage('dashboard');
  }

  if(authLoading) return <div className="app"><p className="content">Загрузка…</p></div>;
  if(!user) return <div className={'app '+(dark?'dark':'')}><Auth onSuccess={(account,token)=>{setToken(token);setUser(account);}} onError={setMessage}/>{message&&<div className="toast" role="status">{message}</div>}</div>;

  const pageTitle = navigation.find(item=>item.page===page)?.title || 'Обзор';
  const owned = documents.filter(document=>document.ownerId===user.id);
  const confirmed = owned.filter(document=>document.registrationStatus==='CONFIRMED');

  return <div className={'app '+(dark?'dark':'')}><div className="layout">
    <aside className="sidebar">
      <div className="brand"><div className="brand-icon"><ShieldCheck size={24}/></div><div><b>fts<span>.</span></b><small>File Transfer Service</small></div></div>
      <div className="nav-label">Рабочее пространство</div>
      {navigation.map(({page:itemPage,title,icon:Icon})=><button key={itemPage} title={title} className={'nav '+(page===itemPage?'active':'')} onClick={()=>{setPage(itemPage);setSearch('');setVerification(null);}}><Icon size={18}/><span>{title}</span></button>)}
      <div className="sidebar-bottom"><button className="nav" onClick={signOut}><LogOut size={18}/><span>Выйти</span></button></div>
    </aside>
    <main className="workspace"><header className="topbar"><div className="breadcrumbs">FTS / <strong>{pageTitle}</strong></div><div className="top-actions"><button className="icon-btn" title="Тема" onClick={()=>setDark(!dark)}>◐</button><button className="profile-btn" onClick={()=>setPage('profile')}><div className="avatar">{user.name[0]}</div><strong>{user.name}</strong></button></div></header>
      <div className="content">
        <div className="heading"><div><h1>{pageTitle}</h1><p>{page==='dashboard'?'Ваши файлы и действия':page==='profile'?'Данные учётной записи':'Работа с файлами'}</p></div>{(page==='dashboard'||page==='documents')&&<Button primary onClick={()=>setDialog('upload')}><Upload size={16}/> Загрузить файл</Button>}</div>
        {page==='dashboard'&&<><div className="grid3"><section className="card"><div className="stat-label">Мои документы</div><div className="stat-value">{total}</div></section><section className="card"><div className="stat-label">Подтверждены среди показанных</div><div className="stat-value">{confirmed.length}</div></section><section className="card"><div className="stat-label">Ожидают среди показанных</div><div className="stat-value">{owned.filter(document=>document.registrationStatus!=='CONFIRMED').length}</div></section></div><h2 className="section-title">Последние документы</h2></>}
        {(page==='dashboard'||page==='documents'||page==='incoming'||page==='outgoing')&&<>
          {page!=='dashboard'&&<div className="toolbar"><input className="search" placeholder="Поиск по названию" value={search} onChange={event=>setSearch(event.target.value)}/></div>}
          <section className="table-card"><div className="table-scroll"><table><thead><tr><th>Файл</th><th>Владелец</th><th>Размер</th><th>Загружен</th><th>Регистрация</th></tr></thead><tbody>
            {documents.map(document=><tr key={document.id}><td><button className="doc-name-btn" onClick={()=>openDocument(document)}>{document.name}</button></td><td>{document.ownerName}</td><td>{formatSize(document.size)}</td><td>{formatDate(document.createdAt)}</td><td><Status document={document}/></td></tr>)}
          </tbody></table></div>{documents.length===0&&<div className="empty">Документы не найдены</div>}</section>
        </>}
        {page==='verify'&&<section className="card"><p className="muted">Выберите доступный документ и файл для проверки по подтверждённой записи.</p><label>Документ<select value={verifyId} onChange={event=>{setVerifyId(event.target.value);setVerification(null);}}><option value="">Выберите документ</option>{documents.map(document=><option key={document.id} value={document.id}>{document.name}</option>)}</select></label><input type="file" disabled={!verifyId||busy} onChange={event=>{const file=event.target.files?.[0];if(!file||!verifyId)return;const form=new FormData();form.append('file',file);void run(async()=>setVerification(await request<Verification>(`/api/documents/${verifyId}/verify`,'POST',form)),'Проверка завершена');event.target.value='';}}/>{verification&&<div className="notice section"><strong>{verification.status}</strong><p>{verification.message}</p><p className="small">Текущий хеш: {verification.currentHash}</p></div>}</section>}
        {page==='notifications'&&<section className="card">{notifications.length===0?<div className="empty">Уведомлений нет</div>:notifications.map(item=><div className="activity" key={item.id}><div className="grow"><p>{item.text}</p><span className="muted small">{formatDate(item.createdAt)}</span></div>{!item.read&&<Button onClick={()=>void run(()=>request(`/api/notifications/${item.id}/read`,'PATCH'),'Прочитано')}>Прочитано</Button>}</div>)}</section>}
        {page==='profile'&&<section className="card"><h2>{user.name}</h2><p className="muted space">{user.email}</p><p className="space">Роль: {user.role==='admin'?'администратор':'пользователь'}</p><div className="section"><Button onClick={signOut}>Выйти</Button></div></section>}
      </div>
    </main>
  </div>
  {dialog==='upload'&&<Modal title="Загрузка файла" onClose={()=>setDialog(null)}><p className="muted">Файл сохранится сразу. Регистрация хеша начнётся после подключения сети.</p><input className="space" type="file" disabled={busy} onChange={event=>{const file=event.target.files?.[0];if(!file)return;const form=new FormData();form.append('file',file);void run(()=>request('/api/documents','POST',form),'Файл сохранён. Регистрация ожидается.');}}/></Modal>}
  {selected&&dialog==='document'&&<Modal title="Документ" onClose={()=>setDialog(null)}><h2>{selected.name}</h2><p className="muted space">{formatSize(selected.size)} · {selected.ownerName}</p><div className="section"><Status document={selected}/></div><p className="muted small section">BLAKE2b-256</p><div className="hash">{selected.fileHash}</div>{selected.recordHash&&<><p className="muted small">Хеш записи</p><div className="hash">{selected.recordHash}</div></>}<p className="muted small">Получатели: {selected.recipients.map(item=>item.name).join(', ')||'—'}</p><h3 className="section-title">История</h3>{history.map(item=><div className="activity" key={item.id}>{item.action} · {formatDate(item.createdAt)}</div>)}{history.length===0&&<p className="muted">Событий нет</p>}<div className="actions section"><Button onClick={()=>void run(()=>downloadFile(selected.id,selected.name),'Файл скачан')} disabled={!selected.canDownload||busy}><Download size={16}/> Скачать</Button><Button onClick={()=>{setVerifyId(selected.id);setPage('verify');setDialog(null);}}><FileCheck size={16}/> Проверить</Button>{selected.canShare&&<Button onClick={()=>{setReceiverId('');setDialog('share');request<{items:User[]}>('/api/users/search').then(result=>setReceivers(result.items)).catch(error=>setMessage(error.message));}}><Send size={16}/> Передать</Button>}{selected.canDelete&&<Button danger onClick={()=>setDialog('delete')}><Trash2 size={16}/> Удалить</Button>}{page==='incoming'&&<Button onClick={()=>void run(()=>request(`/api/documents/${selected.id}/received`,'POST'),'Получение отмечено')}>Подтвердить получение</Button>}</div></Modal>}
  {selected&&dialog==='share'&&<Modal title="Передача файла" onClose={()=>setDialog(null)}><p>Выберите получателя для «{selected.name}».</p><label>Получатель<select value={receiverId} onChange={event=>setReceiverId(event.target.value)}><option value="">Выберите пользователя</option>{receivers.filter(item=>item.id!==selected.ownerId&&!selected.recipients.some(recipient=>recipient.id===item.id)).map(item=><option key={item.id} value={item.id}>{item.name} · {item.email}</option>)}</select></label><div className="actions end"><Button onClick={()=>setDialog(null)}>Отмена</Button><Button primary disabled={!receiverId||busy} onClick={()=>void run(()=>request(`/api/documents/${selected.id}/share`,'POST',JSON.stringify({receiverId})),'Документ передан')}>Передать</Button></div></Modal>}
  {selected&&dialog==='delete'&&<Modal title="Удалить документ?" onClose={()=>setDialog(null)}><p>Файл станет недоступен. Метаданные сохранятся.</p><div className="actions end section"><Button onClick={()=>setDialog(null)}>Отмена</Button><Button danger disabled={busy} onClick={()=>void run(()=>request(`/api/documents/${selected.id}`,'DELETE'),'Файл удалён')}>Удалить</Button></div></Modal>}
  {message&&<div className="toast" role="status">{message}</div>}
  </div>;
}
