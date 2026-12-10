import {useEffect, useRef, useState, type FormEvent, type ReactNode} from 'react';
import {Bell, Blocks, Download, FileCheck, Files, Inbox, LayoutDashboard, ListChecks, LogOut, Menu, Network, Send, ShieldCheck, Trash2, Upload, UserRound, Users, X} from 'lucide-react';
import {downloadFile, getToken, request, setToken} from './api/http';
import type {AdminPage, AdminUser, AuditEntry, BlockDetail, BlockSummary, ConsensusSummary, DocumentItem, HistoryItem, NodeSummary, Notification, Page, Paged, RegistrationStatus, User, Verification} from './types';

const LIST_PAGE_SIZE = 20;

const navigation: {page:Page; title:string; icon:typeof Files}[] = [
  {page:'dashboard', title:'Обзор', icon:LayoutDashboard},
  {page:'documents', title:'Мои документы', icon:Files},
  {page:'incoming', title:'Входящие', icon:Inbox},
  {page:'outgoing', title:'Отправленные', icon:Send},
  {page:'verify', title:'Проверка файла', icon:FileCheck},
  {page:'notifications', title:'Уведомления', icon:Bell},
  {page:'profile', title:'Профиль', icon:UserRound},
];

const adminNavigation: {page:AdminPage; title:string; icon:typeof Files}[] = [
  {page:'admin-users', title:'Пользователи', icon:Users},
  {page:'admin-logs', title:'Журнал действий', icon:ListChecks},
  {page:'admin-nodes', title:'Ноды и консенсус', icon:Network},
  {page:'admin-blocks', title:'Цепочка блоков', icon:Blocks},
];

function isAdminPage(page:Page): page is AdminPage {
  return page.startsWith('admin-');
}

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

function OperationFeedback({operation,error}:{operation:string; error:string}) {
  return <>
    {operation&&<p className="notice section" role="status">{operation}…</p>}
    {error&&<p className="notice error section" role="alert">{error}</p>}
  </>;
}

function formatSize(bytes:number) {
  return bytes < 1024 ? `${bytes} Б` : bytes < 1048576 ? `${(bytes/1024).toFixed(1)} КБ` : `${(bytes/1048576).toFixed(1)} МБ`;
}

function formatDate(value:string|number) {
  return new Date(value).toLocaleString('ru-RU');
}

function Status({document}:{document:DocumentItem}) {
  if(document.status==='DELETED') return <span className="tag bad">Удалён</span>;
  const state = document.registrationStatus;
  return <span className={`tag ${state==='CONFIRMED'?'ok':state==='FAILED'?'bad':'wait'}`}>
    {state==='CONFIRMED'?'Подтверждён':state==='FAILED'?'Ошибка':state==='CONFIRMING'?'Согласование':state==='PROPOSED'?'Предложен':'Ожидает регистрации'}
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
    if(register && password.length < 8) {
      onError('Пароль должен содержать не менее 8 символов');
      return;
    }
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
  </div><div className="auth-hero"><ShieldCheck size={70}/><h1>Ваши документы в одном месте.</h1><p>Загружайте файлы и предоставляйте доступ другим пользователям. Статус регистрации хеша виден у каждого документа.</p></div></div>;
}

function AdminPager({page,total,onChange}:{page:number;total:number;onChange:(page:number)=>void}) {
  if(total<=LIST_PAGE_SIZE) return null;
  const lastPage = Math.ceil(total/LIST_PAGE_SIZE);
  return <div className="pager"><span>Найдено: {total}. Страница {page} из {lastPage}</span><div className="actions">
    <Button disabled={page<=1} onClick={()=>onChange(page-1)}>Назад</Button>
    <Button disabled={page>=lastPage} onClick={()=>onChange(page+1)}>Далее</Button>
  </div></div>;
}

function AdminPanel({page,currentUserId}:{page:AdminPage;currentUserId:string}) {
  const loadedPage = useRef<AdminPage|null>(null);
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [logs, setLogs] = useState<AuditEntry[]>([]);
  const [nodes, setNodes] = useState<NodeSummary[]>([]);
  const [consensus, setConsensus] = useState<ConsensusSummary|null>(null);
  const [blocks, setBlocks] = useState<BlockSummary[]>([]);
  const [selectedBlock, setSelectedBlock] = useState<BlockDetail|null>(null);
  const [selectedBlockIndex, setSelectedBlockIndex] = useState<number|null>(null);
  const [search, setSearch] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [activeFilter, setActiveFilter] = useState('');
  const [actionFilter, setActionFilter] = useState('');
  const [levelFilter, setLevelFilter] = useState('');
  const [pageNumber, setPageNumber] = useState(1);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [actionBusy, setActionBusy] = useState('');
  const [actionError, setActionError] = useState('');
  const [blockLoading, setBlockLoading] = useState(false);
  const [blockError, setBlockError] = useState('');
  const [revision, setRevision] = useState(0);

  useEffect(()=>{
    const timer = window.setTimeout(()=>setSearchQuery(search),250);
    return ()=>window.clearTimeout(timer);
  },[search]);

  useEffect(()=>{
    let active = true;
    async function refresh(showLoading = false) {
      if(showLoading) {
        if(loadedPage.current!==page) setLoading(true);
        setError('');
      }
      try {
        if(page==='admin-users') {
          const query = new URLSearchParams({q:searchQuery,page:String(pageNumber),pageSize:String(LIST_PAGE_SIZE)});
          if(activeFilter) query.set('active',activeFilter);
          const result = await request<Paged<AdminUser>>(`/api/admin/users?${query}`);
          if(active) {setUsers(result.items);setTotal(result.total);setError('');}
        } else if(page==='admin-logs') {
          const query = new URLSearchParams({page:String(pageNumber),pageSize:String(LIST_PAGE_SIZE)});
          if(actionFilter.trim()) query.set('action',actionFilter.trim());
          if(levelFilter) query.set('level',levelFilter);
          const result = await request<Paged<AuditEntry>>(`/api/admin/logs?${query}`);
          if(active) {setLogs(result.items);setTotal(result.total);setError('');}
        } else if(page==='admin-nodes') {
          const [nodeResult,consensusResult] = await Promise.all([
            request<{items:NodeSummary[]}>('/api/admin/nodes'),
            request<ConsensusSummary>('/api/admin/consensus'),
          ]);
          if(active) {setNodes(nodeResult.items);setConsensus(consensusResult);setError('');}
        } else {
          const query = new URLSearchParams({page:String(pageNumber),pageSize:String(LIST_PAGE_SIZE)});
          const result = await request<Paged<BlockSummary>>(`/api/admin/blocks?${query}`);
          if(active) {setBlocks(result.items);setTotal(result.total);setError('');}
        }
        if(active) loadedPage.current = page;
      } catch(failure) {
        if(active) setError((failure as Error).message);
      } finally {
        if(active && showLoading) setLoading(false);
      }
    }
    void refresh(true);
    const interval = page==='admin-nodes'||page==='admin-blocks'
      ? window.setInterval(()=>void refresh(),5000) : null;
    return ()=>{active=false;if(interval!==null)window.clearInterval(interval);};
  },[page,searchQuery,activeFilter,actionFilter,levelFilter,pageNumber,revision]);

  async function changeUserActive(target:AdminUser) {
    setActionBusy(target.id);
    setActionError('');
    try {
      const updated = await request<AdminUser>(
        `/api/admin/users/${target.id}/active`, 'PATCH', JSON.stringify({active:!target.active})
      );
      setUsers(items=>items.map(item=>item.id===updated.id?updated:item));
      setRevision(value=>value+1);
    } catch(failure) {
      setActionError((failure as Error).message);
    } finally {
      setActionBusy('');
    }
  }

  async function openBlock(index:number) {
    setSelectedBlockIndex(index);
    setSelectedBlock(null);
    setBlockLoading(true);
    setBlockError('');
    try {
      setSelectedBlock(await request<BlockDetail>(`/api/admin/blocks/${index}`));
    } catch(failure) {
      setBlockError((failure as Error).message);
    } finally {
      setBlockLoading(false);
    }
  }

  const refreshButton = <Button onClick={()=>setRevision(value=>value+1)}>Обновить</Button>;
  return <>
    <div className="actions admin-actions">{refreshButton}</div>
    {page==='admin-users'&&<div className="toolbar">
      <input className="search" aria-label="Поиск пользователя" placeholder="Имя или email" value={search} onChange={event=>{setSearch(event.target.value);setPageNumber(1);}}/>
      <select className="filter-control" aria-label="Состояние пользователя" value={activeFilter} onChange={event=>{setActiveFilter(event.target.value);setPageNumber(1);}}><option value="">Все</option><option value="true">Активные</option><option value="false">Заблокированные</option></select>
    </div>}
    {page==='admin-logs'&&<div className="toolbar">
      <input className="search" aria-label="Действие" placeholder="Действие, например USER_BLOCK" value={actionFilter} onChange={event=>{setActionFilter(event.target.value);setPageNumber(1);}}/>
      <select className="filter-control" aria-label="Уровень события" value={levelFilter} onChange={event=>{setLevelFilter(event.target.value);setPageNumber(1);}}><option value="">Все уровни</option><option value="info">Информация</option><option value="warning">Предупреждение</option><option value="error">Ошибка</option></select>
    </div>}
    {error&&<div className="notice error section" role="alert"><span>{error}</span>{refreshButton}</div>}
    {actionError&&<div className="notice error section" role="alert">{actionError}</div>}
    {loading?<div className="card empty" role="status">Загрузка данных…</div>:!error&&<>
      {page==='admin-users'&&<><p className="table-hint">Таблица прокручивается вправо</p><section className="table-card"><div className="table-scroll" role="region" aria-label="Список пользователей" tabIndex={0}><table><thead><tr><th>Имя</th><th>Email</th><th>Роль</th><th>Состояние</th><th>Создан</th><th>Действие</th></tr></thead><tbody>
        {users.map(item=><tr key={item.id}><td>{item.name}</td><td>{item.email}</td><td>{item.role==='admin'?'Администратор':'Пользователь'}</td><td><span className={`tag ${item.active?'ok':'bad'}`}>{item.active?'Активен':'Заблокирован'}</span></td><td>{formatDate(item.createdAt)}</td><td>{item.id!==currentUserId&&<Button disabled={!!actionBusy} danger={item.active} onClick={()=>void changeUserActive(item)}>{actionBusy===item.id?'Подождите…':item.active?'Заблокировать':'Разблокировать'}</Button>}</td></tr>)}
      </tbody></table></div>{users.length===0&&<div className="empty">Пользователи не найдены</div>}</section><AdminPager page={pageNumber} total={total} onChange={setPageNumber}/></>}
      {page==='admin-logs'&&<><p className="table-hint">Таблица прокручивается вправо</p><section className="table-card"><div className="table-scroll" role="region" aria-label="Журнал действий" tabIndex={0}><table><thead><tr><th>Время</th><th>Действие</th><th>Уровень</th><th>Пользователь</th><th>Документ</th><th>Нода</th><th>Детали</th></tr></thead><tbody>
        {logs.map(item=><tr key={item.id}><td>{formatDate(item.createdAt)}</td><td>{item.action}</td><td>{item.level}</td><td>{item.userId||'—'}</td><td>{item.documentId||'—'}</td><td>{item.nodeId||'—'}</td><td className="admin-details">{JSON.stringify(item.details)}</td></tr>)}
      </tbody></table></div>{logs.length===0&&<div className="empty">Событий нет</div>}</section><AdminPager page={pageNumber} total={total} onChange={setPageNumber}/></>}
      {page==='admin-nodes'&&<>
        <div className="grid3">{nodes.map(node=><section className="card" key={node.nodeId}><div className="split"><h2>Нода {node.nodeId}</h2><span className={`tag ${node.online?'ok':'bad'}`}>{node.online?'На связи':'Недоступна'}</span></div>
          {node.online?<><div className="kv"><span>Роль</span><strong>{node.leader?'Лидер':'Участник'}</strong></div><div className="kv"><span>Высота</span><strong>{node.height??'—'}</strong></div><div className="kv"><span>Цепочка</span><strong>{node.chainValid?'Валидна':'Повреждена'}</strong></div><div className="kv"><span>Ожидающие в ответе</span><strong>{node.pendingShown??0}</strong></div><div className="kv"><span>Предложение</span><strong>{node.proposalHeight??'—'}</strong></div>{node.halted!==null&&node.halted!==undefined&&<div className="kv"><span>Сеть остановлена</span><strong>{node.halted?'Да':'Нет'}</strong></div>}<p className="muted small section">Хеш вершины</p><div className="hash">{node.tipHash||'—'}</div></>:<p className="notice error section">{node.errorCode||'Нет ответа от ноды'}</p>}
        </section>)}</div>
        {consensus&&<section className="card section"><h2>Консенсус ноды {consensus.node.nodeId}</h2><div className="kv"><span>Сеть</span><strong>{consensus.networkId} · протокол {consensus.protocolVersion}</strong></div><div className="kv"><span>Лидер</span><strong>{consensus.leaderId}</strong></div><div className="kv"><span>Текущее предложение</span><strong>{consensus.currentProposal?.height??'Нет'}</strong></div><div className="kv"><span>Голоса</span><strong>{consensus.votes.map(vote=>vote.nodeId).join(', ')||'Нет'}</strong></div>{consensus.validation.issues.map((issue,index)=><p className="notice error section" key={index}>{issue.code}: {issue.message}</p>)}</section>}
      </>}
      {page==='admin-blocks'&&<><section className="table-card"><div className="table-scroll"><table><thead><tr><th>Блок</th><th>Время</th><th>Записи</th><th>Голоса</th><th>Хеш</th></tr></thead><tbody>
        {blocks.map(block=><tr key={block.index}><td><button className="doc-name-btn" onClick={()=>void openBlock(block.index)}>#{block.index}</button></td><td>{formatDate(block.timestamp)}</td><td>{block.recordCount}</td><td>{block.voteNodeIds.join(', ')||'Genesis'}</td><td><code title={block.hash}>{block.hash.slice(0,20)}…</code></td></tr>)}
      </tbody></table></div>{blocks.length===0&&<div className="empty">Блоков нет</div>}</section><AdminPager page={pageNumber} total={total} onChange={setPageNumber}/></>}
    </>}
    {selectedBlockIndex!==null&&page==='admin-blocks'&&<section className="card section"><h2>Блок #{selectedBlockIndex}</h2>
      {blockLoading?<p className="muted section" role="status">Загрузка блока…</p>:blockError?<p className="notice error section" role="alert">{blockError}</p>:selectedBlock&&<><div className="kv"><span>Время</span><strong>{formatDate(selectedBlock.block.timestamp)}</strong></div><p className="muted small section">Хеш блока</p><div className="hash">{selectedBlock.block.hash}</div><p className="muted small">Предыдущий хеш</p><div className="hash">{selectedBlock.block.prevHash}</div><h3 className="section-title">Записи ({selectedBlock.block.records.length})</h3>{selectedBlock.block.records.length===0&&<p className="muted">Genesis</p>}{selectedBlock.block.records.map(record=><div className="admin-record" key={record.recordId}><div className="kv"><span>ID документа</span><strong>{record.documentId}</strong></div><p className="muted small">Хеш файла</p><div className="hash">{record.fileHash}</div><p className="muted small">Хеш записи</p><div className="hash">{record.recordHash}</div></div>)}<h3 className="section-title">Сертификат</h3>{selectedBlock.certificate?<><p className="muted small">Предложение: {selectedBlock.certificate.proposalId}</p><p className="space">Голоса: {selectedBlock.certificate.votes.map(vote=>vote.nodeId).join(', ')}</p></>:<p className="muted">Genesis без сертификата</p>}</>}
    </section>}
  </>;
}

export default function App() {
  const [user, setUser] = useState<User|null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [page, setPage] = useState<Page>('dashboard');
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [total, setTotal] = useState(0);
  const [selected, setSelected] = useState<DocumentItem|null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [receivers, setReceivers] = useState<User[]>([]);
  const [receiversLoading, setReceiversLoading] = useState(false);
  const [receiversError, setReceiversError] = useState('');
  const [receiverSearch, setReceiverSearch] = useState('');
  const [receiverId, setReceiverId] = useState('');
  const [dialog, setDialog] = useState<'upload'|'document'|'share'|'delete'|null>(null);
  const [verifyId, setVerifyId] = useState('');
  const [verification, setVerification] = useState<Verification|null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [operation, setOperation] = useState('');
  const [operationError, setOperationError] = useState('');
  const [search, setSearch] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [listPage, setListPage] = useState(1);
  const [registrationFilter, setRegistrationFilter] = useState<RegistrationStatus|''>('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [contentLoading, setContentLoading] = useState(false);
  const [contentError, setContentError] = useState('');
  const [dark, setDark] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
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
    const timer = window.setTimeout(()=>setSearchQuery(search),250);
    return ()=>window.clearTimeout(timer);
  },[search]);

  useEffect(()=>{
    if(dialog!=='share') return;
    let active = true;
    setReceiversLoading(true);
    setReceiversError('');
    const timer = window.setTimeout(()=>{
      request<{items:User[]}>(`/api/users/search?q=${encodeURIComponent(receiverSearch)}`)
        .then(result=>{if(active)setReceivers(result.items);})
        .catch(error=>{if(active)setReceiversError((error as Error).message);})
        .finally(()=>{if(active)setReceiversLoading(false);});
    },250);
    return ()=>{active=false;window.clearTimeout(timer);};
  },[dialog,receiverSearch]);

  useEffect(()=>{
    if(!user || isAdminPage(page)) return;
    let active = true;
    async function refresh(showLoading = false) {
      if(showLoading && active) {setContentLoading(true);setContentError('');}
      try {
        if(page==='notifications') {
          const result = await request<{items:Notification[]}>('/api/notifications');
          if(active) {setNotifications(result.items);setContentError('');}
        } else if(page==='verify') {
          const query = `?q=${encodeURIComponent(searchQuery)}&pageSize=100`;
          const [ownedResult,incomingResult] = await Promise.all([
            request<Paged<DocumentItem>>(`/api/documents${query}`),
            request<Paged<DocumentItem>>(`/api/documents/incoming${query}`),
          ]);
          const available = [...ownedResult.items,...incomingResult.items];
          if(active) {
            setDocuments(available.filter((document,index)=>available.findIndex(item=>item.id===document.id)===index));
            setContentError('');
          }
        } else if(page==='dashboard' || page==='documents' || page==='incoming' || page==='outgoing') {
          const suffix = page==='incoming'?'/incoming':page==='outgoing'?'/outgoing':'';
          if(page!=='dashboard' && dateFrom && dateTo && dateFrom>dateTo) {
            throw new Error('Начальная дата позже конечной');
          }
          const query = new URLSearchParams({
            q:page==='dashboard'?'':searchQuery,
            page:String(page==='dashboard'?1:listPage),
            pageSize:String(page==='dashboard'?100:LIST_PAGE_SIZE),
          });
          if(page!=='dashboard') {
            if(registrationFilter) query.set('registrationStatus',registrationFilter);
            if(dateFrom) query.set('dateFrom',dateFrom);
            if(dateTo) query.set('dateTo',dateTo);
          }
          const result = await request<Paged<DocumentItem>>(`/api/documents${suffix}?${query}`);
          if(active) {
            setDocuments(result.items);
            setTotal(result.total);
            setContentError('');
            if(page==='incoming' && dialog==='document' && selected &&
              !result.items.some(document=>document.id===selected.id)) {
              setSelected(null);
              setDialog(null);
              setMessage('Доступ к документу отозван');
            }
            if(page!=='dashboard' && result.total>0 && listPage>Math.ceil(result.total/LIST_PAGE_SIZE)) {
              setListPage(Math.ceil(result.total/LIST_PAGE_SIZE));
            }
          }
        }
      } catch(error) {
        if(active) setContentError((error as Error).message);
      } finally {
        if(active && showLoading) setContentLoading(false);
      }
    }
    void refresh(true);
    const interval = page==='profile' ? null : window.setInterval(()=>void refresh(),5000);
    return ()=>{active=false;if(interval!==null)window.clearInterval(interval);};
  },[user,page,searchQuery,listPage,registrationFilter,dateFrom,dateTo,revision,dialog,selected?.id]);

  useEffect(()=>{
    if(!message) return;
    const timer = window.setTimeout(()=>setMessage(''),4000);
    return ()=>window.clearTimeout(timer);
  },[message]);

  async function run(action:()=>Promise<unknown>, success:string, label:string) {
    setBusy(true);
    setOperation(label);
    setOperationError('');
    try {
      await action();
      setMessage(success);
      setRevision(value=>value+1);
      setDialog(null);
    } catch(error) {
      const errorMessage = (error as Error).message;
      setOperationError(errorMessage);
      setMessage(errorMessage);
    } finally {
      setBusy(false);
      setOperation('');
    }
  }

  function openDocument(document:DocumentItem) {
    setSelected(document);
    setDialog('document');
    setHistory([]);
    setHistoryLoading(true);
    setHistoryError('');
    setOperationError('');
    request<{items:HistoryItem[]}>(`/api/documents/${document.id}/history`)
      .then(result=>setHistory(result.items))
      .catch(error=>setHistoryError((error as Error).message))
      .finally(()=>setHistoryLoading(false));
  }

  function signOut() {
    setToken(null);
    setUser(null);
    setPage('dashboard');
  }

  function navigate(nextPage:Page) {
    setPage(nextPage);
    setSidebarOpen(false);
    setSearch('');
    setListPage(1);
    setRegistrationFilter('');
    setDateFrom('');
    setDateTo('');
    setContentError('');
    setOperationError('');
    setVerification(null);
  }

  if(authLoading) return <div className="app"><p className="content">Загрузка…</p></div>;
  if(!user) return <div className={'app '+(dark?'dark':'')}><Auth onSuccess={(account,token)=>{setToken(token);setUser(account);}} onError={setMessage}/>{message&&<div className="toast" role="status">{message}</div>}</div>;

  const pageTitle = [...navigation,...adminNavigation].find(item=>item.page===page)?.title || 'Обзор';
  const owned = documents.filter(document=>document.ownerId===user.id);
  const confirmed = owned.filter(document=>document.registrationStatus==='CONFIRMED');

  return <div className={'app '+(dark?'dark':'')}><div className="layout">
    <aside id="main-navigation" className={`sidebar ${sidebarOpen?'expanded':''}`}>
      <div className="brand"><div className="brand-icon"><ShieldCheck size={24}/></div><div><b>fts<span>.</span></b><small>File Transfer Service</small></div><button className="icon-btn sidebar-close" aria-label="Закрыть меню" onClick={()=>setSidebarOpen(false)}><X size={18}/></button></div>
      <div className="nav-label">Рабочее пространство</div>
      {navigation.map(({page:itemPage,title,icon:Icon})=><button key={itemPage} title={title} className={'nav '+(page===itemPage?'active':'')} onClick={()=>navigate(itemPage)}><Icon size={18}/><span>{title}</span></button>)}
      {user.role==='admin'&&<><div className="nav-label">Администрирование</div>{adminNavigation.map(({page:itemPage,title,icon:Icon})=><button key={itemPage} title={title} className={'nav '+(page===itemPage?'active':'')} onClick={()=>navigate(itemPage)}><Icon size={18}/><span>{title}</span></button>)}</>}
      <div className="sidebar-bottom"><button className="nav" onClick={signOut}><LogOut size={18}/><span>Выйти</span></button></div>
    </aside>
    {sidebarOpen&&<button className="sidebar-backdrop" aria-label="Закрыть меню" onClick={()=>setSidebarOpen(false)}/>}
    <main className="workspace"><header className="topbar"><div className="breadcrumbs"><button className="icon-btn mobile-menu" aria-label="Открыть меню" aria-controls="main-navigation" aria-expanded={sidebarOpen} onClick={()=>setSidebarOpen(true)}><Menu size={19}/></button> FTS / <strong>{pageTitle}</strong></div><div className="top-actions"><button className="icon-btn" title="Тема" onClick={()=>setDark(!dark)}>◐</button><button className="profile-btn" onClick={()=>navigate('profile')}><div className="avatar">{user.name[0]}</div><strong>{user.name}</strong></button></div></header>
      <div className="content">
         <div className="heading"><div><h1>{pageTitle}</h1><p>{isAdminPage(page)?'Реальные данные сервиса':page==='dashboard'?'Ваши файлы и действия':page==='profile'?'Данные учётной записи':'Работа с файлами'}</p></div>{(page==='dashboard'||page==='documents')&&<Button primary onClick={()=>{setOperationError('');setDialog('upload');}}><Upload size={16}/> Загрузить файл</Button>}</div>
        {page==='dashboard'&&<><div className="grid3"><section className="card"><div className="stat-label">Мои документы</div><div className="stat-value">{total}</div></section><section className="card"><div className="stat-label">Подтверждены среди показанных</div><div className="stat-value">{confirmed.length}</div></section><section className="card"><div className="stat-label">Ожидают среди показанных</div><div className="stat-value">{owned.filter(document=>document.registrationStatus!=='CONFIRMED').length}</div></section></div><h2 className="section-title">Последние документы</h2></>}
        {(page==='dashboard'||page==='documents'||page==='incoming'||page==='outgoing')&&<>
           {page!=='dashboard'&&<div className="toolbar">
             <input className="search" aria-label="Поиск по названию" placeholder="Поиск по названию" value={search} onChange={event=>{setSearch(event.target.value);setListPage(1);}}/>
             <select className="filter-control" aria-label="Статус регистрации" value={registrationFilter} onChange={event=>{setRegistrationFilter(event.target.value as RegistrationStatus|'');setListPage(1);}}>
               <option value="">Все статусы</option><option value="PENDING">Ожидает</option><option value="PROPOSED">Предложен</option><option value="CONFIRMING">Согласование</option><option value="CONFIRMED">Подтверждён</option><option value="FAILED">Ошибка</option>
             </select>
             <label className="filter-date">С <input type="date" value={dateFrom} onChange={event=>{setDateFrom(event.target.value);setListPage(1);}}/></label>
             <label className="filter-date">По <input type="date" value={dateTo} onChange={event=>{setDateTo(event.target.value);setListPage(1);}}/></label>
           </div>}
           {contentError&&<div className="notice error section" role="alert"><span>{contentError}</span><Button onClick={()=>setRevision(value=>value+1)}>Повторить</Button></div>}
          <section className="table-card"><div className="table-scroll"><table><thead><tr><th>Файл</th><th>Владелец</th><th>Размер</th><th>Загружен</th><th>Регистрация</th></tr></thead><tbody>
             {!contentLoading&&!contentError&&documents.map(document=><tr key={document.id}><td><button className="doc-name-btn" onClick={()=>openDocument(document)}>{document.name}</button></td><td>{document.ownerName}</td><td>{formatSize(document.size)}</td><td>{formatDate(document.createdAt)}</td><td><Status document={document}/></td></tr>)}
           </tbody></table></div>{contentLoading?<div className="empty" role="status">Загрузка документов…</div>:!contentError&&documents.length===0&&<div className="empty">Документы не найдены</div>}</section>
           {page!=='dashboard'&&!contentError&&!contentLoading&&total>0&&<div className="pager"><span>Найдено: {total}. Страница {listPage} из {Math.ceil(total/LIST_PAGE_SIZE)}</span><div className="actions"><Button disabled={listPage<=1} onClick={()=>setListPage(value=>value-1)}>Назад</Button><Button disabled={listPage>=Math.ceil(total/LIST_PAGE_SIZE)} onClick={()=>setListPage(value=>value+1)}>Далее</Button></div></div>}
        </>}
        {page==='verify'&&<section className="card">
          <p className="muted">Выберите доступный документ и файл для проверки по подтверждённой записи.</p>
          <label>Поиск документа<input value={search} onChange={event=>{setSearch(event.target.value);setVerifyId('');setVerification(null);}} placeholder="Название файла"/></label>
          {contentError&&<div className="notice error section" role="alert">{contentError}</div>}
          {contentLoading&&<p className="muted section" role="status">Загрузка документов…</p>}
          <label>Документ<select value={verifyId} disabled={contentLoading||!!contentError} onChange={event=>{setVerifyId(event.target.value);setVerification(null);}}><option value="">Выберите документ</option>{documents.map(document=><option key={document.id} value={document.id}>{document.name}</option>)}</select></label>
          <input type="file" disabled={!verifyId||busy||contentLoading||!!contentError} onChange={event=>{const file=event.target.files?.[0];if(!file||!verifyId)return;const form=new FormData();form.append('file',file);setVerification(null);void run(async()=>setVerification(await request<Verification>(`/api/documents/${verifyId}/verify`,'POST',form)),'Проверка завершена','Проверка файла');event.target.value='';}}/>
          <OperationFeedback operation={operation} error={operationError}/>
          {verification&&<div className="notice section"><strong>{verification.status==='VALID'?'Целостность подтверждена':verification.status==='INVALID'?'Файл не совпадает':verification.status==='CHAIN_INVALID'?'Ошибка цепочки':'Ожидает подтверждения'}</strong><p>{verification.message}</p><p className="small">Текущий хеш: {verification.currentHash}</p></div>}
        </section>}
        {page==='notifications'&&<section className="card">
          {contentError&&<div className="notice error" role="alert">{contentError}</div>}
          {contentLoading?<div className="empty" role="status">Загрузка уведомлений…</div>:!contentError&&notifications.length===0?<div className="empty">Уведомлений нет</div>:!contentError&&notifications.map(item=><div className="activity" key={item.id}><div className="grow"><p>{item.text}</p><span className="muted small">{formatDate(item.createdAt)}</span></div>{!item.read&&<Button disabled={busy} onClick={()=>void run(()=>request(`/api/notifications/${item.id}/read`,'PATCH'),'Прочитано','Обновление уведомления')}>Прочитано</Button>}</div>)}
          <OperationFeedback operation={operation} error={operationError}/>
        </section>}
        {page==='profile'&&<section className="card"><h2>{user.name}</h2><p className="muted space">{user.email}</p><p className="space">Роль: {user.role==='admin'?'администратор':'пользователь'}</p><div className="section"><Button onClick={signOut}>Выйти</Button></div></section>}
        {user.role==='admin'&&isAdminPage(page)&&<AdminPanel key={page} page={page} currentUserId={user.id}/>}
      </div>
    </main>
  </div>
  {dialog==='upload'&&<Modal title="Загрузка файла" onClose={()=>setDialog(null)}>
    <p className="muted">Файл сохранится сразу. Регистрация хеша начнётся автоматически; её статус появится в списке.</p>
    <input className="space" type="file" disabled={busy} onChange={event=>{const file=event.target.files?.[0];if(!file)return;const form=new FormData();form.append('file',file);void run(()=>request('/api/documents','POST',form),'Файл сохранён. Регистрация ожидается.','Загрузка файла');}}/>
    <OperationFeedback operation={operation} error={operationError}/>
  </Modal>}
  {selected&&dialog==='document'&&<Modal title="Документ" onClose={()=>setDialog(null)}>
    <h2>{selected.name}</h2><p className="muted space">{formatSize(selected.size)} · {selected.ownerName}</p>
    <div className="section"><Status document={selected}/></div>
    <p className="muted small section">BLAKE2b-256</p><div className="hash">{selected.fileHash}</div>
    {selected.recordHash&&<><p className="muted small">Хеш записи</p><div className="hash">{selected.recordHash}</div></>}
    <p className="muted small">Получатели: {selected.recipients.map(item=>item.name).join(', ')||'—'}</p>
    <h3 className="section-title">История</h3>
    {historyLoading?<p className="muted" role="status">Загрузка истории…</p>:historyError?<p className="notice error" role="alert">{historyError}</p>:history.length===0?<p className="muted">Событий нет</p>:history.map(item=><div className="activity" key={item.id}>{item.action} · {formatDate(item.createdAt)}</div>)}
    <div className="actions section">
      <Button onClick={()=>void run(()=>downloadFile(selected.id,selected.name),'Файл скачан','Скачивание файла')} disabled={!selected.canDownload||busy}><Download size={16}/> Скачать</Button>
      <Button onClick={()=>{setSearch('');setSearchQuery('');setVerifyId(selected.id);setPage('verify');setDialog(null);setOperationError('');}}><FileCheck size={16}/> Проверить</Button>
      {selected.canShare&&<Button onClick={()=>{setReceiverId('');setReceiverSearch('');setReceivers([]);setOperationError('');setDialog('share');}}><Send size={16}/> Передать</Button>}
      {selected.canDelete&&<Button danger onClick={()=>{setOperationError('');setDialog('delete');}}><Trash2 size={16}/> Удалить</Button>}
      {page==='incoming'&&(selected.recipients.find(recipient=>recipient.id===user.id)?.receivedAt
        ? <span className="tag ok">Получение подтверждено</span>
        : <Button disabled={busy} onClick={()=>void run(()=>request(`/api/documents/${selected.id}/received`,'POST'),'Получение отмечено','Подтверждение получения')}>Подтвердить получение</Button>)}
    </div>
    <OperationFeedback operation={operation} error={operationError}/>
  </Modal>}
  {selected&&dialog==='share'&&<Modal title="Передача файла" onClose={()=>setDialog(null)}>
    <p>Выберите получателя для «{selected.name}».</p>
    <label>Поиск пользователя<input value={receiverSearch} onChange={event=>{setReceiverSearch(event.target.value);setReceiverId('');}} placeholder="Имя или email"/></label>
    <label>Получатель<select value={receiverId} disabled={receiversLoading||!!receiversError} onChange={event=>setReceiverId(event.target.value)}><option value="">Выберите пользователя</option>{receivers.filter(item=>item.id!==selected.ownerId&&!selected.recipients.some(recipient=>recipient.id===item.id)).map(item=><option key={item.id} value={item.id}>{item.name} · {item.email}</option>)}</select></label>
    {receiversLoading&&<p className="muted" role="status">Поиск пользователей…</p>}
    {receiversError&&<p className="notice error" role="alert">{receiversError}</p>}
    <OperationFeedback operation={operation} error={operationError}/>
    <div className="actions end"><Button onClick={()=>setDialog(null)}>Отмена</Button><Button primary disabled={!receiverId||busy||receiversLoading||!!receiversError} onClick={()=>void run(()=>request(`/api/documents/${selected.id}/share`,'POST',JSON.stringify({receiverId})),'Документ передан','Передача файла')}>Передать</Button></div>
  </Modal>}
  {selected&&dialog==='delete'&&<Modal title="Удалить документ?" onClose={()=>setDialog(null)}>
    <p>Файл станет недоступен. Метаданные сохранятся.</p>
    <OperationFeedback operation={operation} error={operationError}/>
    <div className="actions end section"><Button onClick={()=>setDialog(null)}>Отмена</Button><Button danger disabled={busy} onClick={()=>void run(()=>request(`/api/documents/${selected.id}`,'DELETE'),'Файл удалён','Удаление файла')}>Удалить</Button></div>
  </Modal>}
  {message&&<div className="toast" role="status">{message}</div>}
  </div>;
}
