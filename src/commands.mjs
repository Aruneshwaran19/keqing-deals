const sub = (name, description, options = []) => ({type:1,name,description,options});
export const commands = [{
  name:"deals", description:"Configure ViperHub Steam deal announcements",
  default_member_permissions:"32", dm_permission:false,
  options:[
    sub("discount","Set the minimum percentage off",[{type:4,name:"percent",description:"Minimum discount (1–100)",required:true,min_value:1,max_value:100}]),
    sub("channel","Choose the announcement channel",[{type:7,name:"target",description:"A text or announcement channel",required:true,channel_types:[0,5]}]),
    sub("toggle","Enable or pause automatic announcements",[{type:5,name:"enabled",description:"Whether alerts are enabled",required:true}]),
    sub("limit","Set maximum deal posts per scan",[{type:4,name:"count",description:"Maximum deals (1–10)",required:true,min_value:1,max_value:10}]),
    sub("status","Show current settings"),
    sub("test","Send a clearly labelled sample to the configured channel")
  ]
}];
