from infras.primary_db.services.employee_service import EmployeeService,AsyncSession
from schemas.v1.request_schemas.employee_schemas import CreateEmployeeSchema,UpdateEmployeeSchema,GetEmployeeByIdSchema,GetAllEmployeesSchema,GetEmployeeByShopIdSchema,VerifyEmployeeSchema,DeleteEmployeeSchema,SendVerifyEmployeeSchema,VerifyEmployeeTokenSchema
from schemas.v1.response_schemas.user_schemas.employee_schemas import EmployeeGetResponseSchema,EmployeeCreateResponseSchema,EmployeeDeleteResponseSchema,EmployeeUpdateResponseSchema
from core.data_formats.enums.employee_enums import EmployeeRoleEnums
from infras.primary_db.services.shop_service import ShopService
from fastapi.exceptions import HTTPException
from hyperlocal_platform.core.enums.timezone_enum import TimeZoneEnum
from hyperlocal_platform.core.models.req_res_models import SuccessResponseTypDict,BaseResponseTypDict,ErrorResponseTypDict
from typing import Optional, List
from icecream import ic
from core.utils.token_utils import generate_verification_token, decode_verification_token
from core.utils.email_sender import send_verification_email

class HandleEmployeeRequest:
    def __init__(self,session:AsyncSession):
        self.session=session

    async def create(self,data:CreateEmployeeSchema,user_id:str,backend_url:str=None):
        # Check if the email being added belongs to the shop owner
        # try:
            # from schemas.v1.request_schemas.shop_schemas import GetShopByIdSchema
        #     shop_detail = await ShopService(session=self.session).getby_id(GetShopByIdSchema(shop_id=data.shop_id))
        #     if shop_detail:
        #         owner_user_id = shop_detail.get("user_id")
        #         if owner_user_id:
        #             from sqlalchemy import select
        #             from infras.primary_db.models.user_model import Users
        #             owner_stmt = select(Users.email).where(Users.id == owner_user_id)
        #             owner_email = (await self.session.execute(owner_stmt)).scalar_one_or_none()
                    
        #             if owner_email and owner_email.strip().lower() == data.email.strip().lower():
        #                 raise HTTPException(
        #                     status_code=400,
        #                     detail=ErrorResponseTypDict(
        #                         msg="Error : Creating Employee",
        #                         description="Shop owner cannot be added as an employee",
        #                         success=False,
        #                         status_code=400
        #                     )
        #                 )
        # except HTTPException:
        #     raise
        # except Exception as e:
        #     ic(f"Error checking shop owner: {e}")

        # Check if employee already exists by email in this shop
        is_emp_exists=await EmployeeService(session=self.session).verify_employee(data=VerifyEmployeeSchema(shop_id=data.shop_id,email=data.email))
        if is_emp_exists['exists']:
            raise HTTPException(
                status_code=409,
                detail=ErrorResponseTypDict(
                    msg="Error : Creating Employee",
                    description="Employee already exists in this shop",
                    success=False,
                    status_code=409
                )
            )
        
        res = await EmployeeService(session=self.session).create(data=data, owner_user_id=user_id, backend_url=backend_url)
        if res:
            return SuccessResponseTypDict(
                detail=BaseResponseTypDict(
                    msg="Employee invited successfully. Verification email sent.",
                    status_code=201,
                    success=True
                ),
                data=res
            )
        
        raise HTTPException(
            status_code=500,
            detail=ErrorResponseTypDict(
                msg="Error : Creating Employee",
                description="Database insert failed",
                success=False,
                status_code=500
            )
        )


    async def create_bulk(self, data: List[CreateEmployeeSchema], user_id: str, backend_url: str = None):
        created_list = []
        for item in data:
            try:
                res_obj = await self.create(data=item, user_id=user_id, backend_url=backend_url)
                if isinstance(res_obj, dict) and res_obj.get("data"):
                    created_list.append(res_obj["data"])
            except Exception as e:
                ic(f"Error creating bulk employee item: {e}")

        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Bulk employees created successfully",
                status_code=201,
                success=True
            ),
            data=created_list
        )



    async def update(self,data:UpdateEmployeeSchema):
        res=await EmployeeService(session=self.session).update(data=data)
        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employee Updated Successfully",
                status_code=200,
                success=True
            ),
            data=res
        )
    

    async def verify_token(self,data:VerifyEmployeeTokenSchema):
        res = await EmployeeService(session=self.session).accept_employee(token=data.token)
        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employee invitation accepted and verified successfully",
                status_code=200,
                success=True
            ),
            data=res
        )

    async def send_verify(self,data:SendVerifyEmployeeSchema, backend_url: str = None):
        data_tocheck=GetEmployeeByIdSchema(id=data.id,shop_id=data.shop_id)
        get_res=await EmployeeService(session=self.session).getby_id(data=data_tocheck)
        ic(get_res)
        if get_res:
            if get_res.get('accepted'):
                return SuccessResponseTypDict(
                    detail=BaseResponseTypDict(
                        msg="Employee is already verified.",
                        status_code=200,
                        success=True
                    ),
                    data=get_res
                )

            email = get_res.get('email')
            if not email and isinstance(get_res.get('additional_infos'), dict):
                email = get_res['additional_infos'].get('email')
            
            if not email:
                try:
                    from infras.read_db.services.employee_service import ReadDbEmployeeService
                    mongo_doc = await ReadDbEmployeeService(payload=None, conditions={}).get_one(
                        queries={"$or": [{"employee_id": data.id}, {"id": data.id}]}
                    )
                    if mongo_doc:
                        email = mongo_doc.get("email")
                except Exception as me:
                    ic(f"Failed mongo lookup in send_verify: {me}")

            if not email:
                raise HTTPException(
                    status_code=400,
                    detail=ErrorResponseTypDict(
                        msg="Error : Sending Verification",
                        description="Employee email not found in record",
                        success=False,
                        status_code=400
                    )
                )

            # Resolve shop name for branded email
            shop_name = "inventQ Store"
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                read_service = ReadDbShopService(payload=None, conditions={"id": data.shop_id})
                shop_doc = await read_service.get_one(queries={"id": data.shop_id, "is_deleted": {"$ne": True}})
                if shop_doc and shop_doc.get("name"):
                    shop_name = shop_doc.get("name")
                elif self.session:
                    from infras.primary_db.repos.shop_repo import ShopRepo
                    from schemas.v1.request_schemas.shop_schemas import GetShopByIdSchema
                    s_res = await ShopRepo(session=self.session).getby_id(data=GetShopByIdSchema(shop_id=data.shop_id))
                    if s_res and getattr(s_res, "name", None):
                        shop_name = getattr(s_res, "name")
            except Exception as se:
                ic(f"Could not resolve shop name in send_verify: {se}")

            token = generate_verification_token(employee_id=data.id, shop_id=data.shop_id)
            sent = await send_verification_email(
                email=email,
                name=get_res.get('name') or 'Employee',
                token=token,
                backend_url=backend_url,
                shop_name=shop_name
            )
            if sent:
                return SuccessResponseTypDict(
                    detail=BaseResponseTypDict(
                        msg="Employee verification email sent successfully.",
                        status_code=201,
                        success=True
                    ),
                    data={"id": data.id, "shop_id": data.shop_id}
                )

        raise HTTPException(
            status_code=400,
            detail=ErrorResponseTypDict(
                msg="Error : Sending Verification",
                description="Employee not found, already invalid, or email delivery failed",
                success=False,
                status_code=400
            )
        )

    

    async def delete(self,data:DeleteEmployeeSchema):
        res=await EmployeeService(session=self.session).delete(data=data)
        ic(res)
        if res:
            return SuccessResponseTypDict(
                detail=BaseResponseTypDict(
                    msg="Employee Deleted Successfully",
                    success=True,
                    status_code=200
                ),
                data=res
            )
        
        raise HTTPException(
            status_code=404,
            detail=ErrorResponseTypDict(
                msg="Error : Deleting employee",
                description="Invalid Employee data (id,shop_id)",
                success=False,
                status_code=404
            )
        )

    async def bulk_delete(self, shop_id: str, ids: List[str]):
        res = await EmployeeService(session=self.session).bulk_delete(shop_id=shop_id, ids=ids)
        await self.session.commit()
        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg=f"Bulk delete completed. {res.get('deleted_count', 0)} deleted, {res.get('failed_count', 0)} failed.",
                status_code=200,
                success=True
            ),
            data=res
        )
    
    async def get_all(self,data:GetAllEmployeesSchema):
        res=await EmployeeService(session=self.session).get(data=data)
        ic(res)

        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employees fetched successfully",
                status_code=200,
                success=True
            ),

            data=res
        )
    
    async def getby_id(self,data:GetEmployeeByIdSchema):
        res=await EmployeeService(session=self.session).getby_id(data=data)

        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employee fetched successfully",
                status_code=200,
                success=True
            ),
            data=res
        )
    
    async def getby_shopid(self,data:GetEmployeeByShopIdSchema):
        res=await EmployeeService(session=self.session).getby_shopid(data=data)
        

        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employee fetched successfully",
                status_code=200,
                success=True
            ),
            data=res
        )
    
    async def search(self,q:str,limit:int):
        # We can implement a simple PG-based search if needed, fallback to empty for now
        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Employee search fetched successfully",
                status_code=200,
                success=True
            ),
            data=[]
        )

    async def get_allowed_modules(self, user_id: str, shop_id: str, role: str = None):
        from core.permissions.role_checker import get_user_role, ROLE_MODULES
        
        if not role:
            role = await get_user_role(user_id=user_id, shop_id=shop_id, session=self.session)
        
        if not role:
            raise HTTPException(status_code=403, detail="Access denied: Not an authorized employee/owner of this shop")
            
        allowed_modules = ROLE_MODULES.get(role, [])
        return SuccessResponseTypDict(
            detail=BaseResponseTypDict(
                msg="Allowed modules fetched successfully",
                status_code=200,
                success=True
            ),
            data=allowed_modules
        )