export type User = {id:string; name:string; email:string; role:'user'|'admin'; active:boolean};
export type Recipient = {id:string; name:string; email:string; receivedAt:string|null};
export type RegistrationStatus = 'PENDING'|'PROPOSED'|'CONFIRMING'|'CONFIRMED'|'FAILED';
export type DocumentItem = {
  id:string; name:string; ownerId:string; ownerName:string; size:number; mimeType:string;
  fileHash:string; createdAt:string; status:'ACTIVE'|'DELETED';
  registrationStatus:RegistrationStatus;
  recordHash:string|null; blockIndex:number|null; blockHash:string|null; confirmedAt:string|null;
  recipients:Recipient[]; canDownload:boolean; canShare:boolean; canDelete:boolean;
};
export type Paged<T> = {items:T[]; total:number; page:number; pageSize:number};
export type Notification = {id:string; documentId:string|null; text:string; read:boolean; createdAt:string};
export type HistoryItem = {id:string; action:string; createdAt:string};
export type Verification = {status:'VALID'|'INVALID'|'NOT_FOUND'|'NOT_CONFIRMED'|'CHAIN_INVALID'; currentHash:string; registeredHash:string|null; blockIndex:number|null; recordHash:string|null; message:string};
export type Page = 'dashboard'|'documents'|'incoming'|'outgoing'|'verify'|'notifications'|'profile';
